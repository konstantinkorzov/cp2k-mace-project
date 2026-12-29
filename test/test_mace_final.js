#!/usr/bin/env node
'use strict';

/**
 * MACE panel backend: final-CP2K progress table, pause flag and retry queue.
 *
 * maceFinal() reads the pipeline checkpoint (results[n].final + final_progress
 * + current) and builds the rows of the table; maceSetPause() writes/removes
 * the flag file the pipeline and CP2K obey; maceRetry() queues sizes in the
 * running pipeline's output directory instead of starting a second pipeline.
 *
 *   node test/test_mace_final.js
 */

const fs = require('fs');
const path = require('path');
const { spawn } = require('child_process');
const procs = require('../src/webserver/procs.js');

const ROOT = path.join(__dirname, '..');
const DIR_REL = path.join('logs', 'mace_final_unit_' + process.pid);
const OUT = path.join(ROOT, DIR_REL);
const EXTRA_OUT = path.join(ROOT, DIR_REL + '_extra');
const LEGACY_OUT = path.join(ROOT, DIR_REL + '_legacy');
const STEP_OUT = path.join(ROOT, DIR_REL + '_step');

let failures = 0;

function check(name, cond, detail) {
    if (cond) {
        console.log('  PASS ' + name);
    } else {
        failures += 1;
        console.log('  FAIL ' + name + (detail ? ' - ' + detail : ''));
    }
}

function cleanup() {
    for (const dir of [OUT, EXTRA_OUT, LEGACY_OUT, STEP_OUT]) {
        try { fs.rmSync(dir, { recursive: true, force: true }); } catch (e) { /* none */ }
    }
}

function finish() {
    cleanup();
    process.exitCode = failures ? 1 : 0;
    console.log(failures ? `FAILED (${failures})` : 'OK');
    process.exit();
}

try {
    fs.mkdirSync(OUT, { recursive: true });
    const now = Date.now() / 1000;
    fs.writeFileSync(path.join(OUT, 'mace_state_Unit.json'), JSON.stringify({
        complete: false,
        stage: 'final_dft',
        data_max: 4,
        updated_at: 1700000000,
        results: {
            2: { geometry: [[0, 0, 0]], final: { ok: true, elapsed_sec: 382.3 } },
            3: { geometry: [[0, 0, 0]], final: {
                ok: false,
                error: 'final CP2K failed (rc=-1, SCF diverged)',
                elapsed_sec: 1660.0, rung: 'consensus' } },
            4: { geometry: [[0, 0, 0]], final: {
                ok: false, error: 'final CP2K failed (rc=-1, SCF did not converge (200 steps))',
                elapsed_sec: 1900.0, rung: 'consensus' } },
            5: { geometry: [[0, 0, 0]], final: { ok: true, elapsed_sec: 5 } },
        },
        final_progress: {
            4: { status: 'retrying', rung: 'restart_full_all', attempts: 1,
                 started_at: now - 30.5,
                 attempts_log: [{ rung: 'restart_full_all', ok: false }] },
        },
        current: { stage: 'final_dft', n: 4, rung: 'restart_full_all',
                   retry: true, started_at: now - 30.5 },
    }));

    // 1) the table rows: done / failed / interrupted (no live process here)
    const fin = procs.maceFinal({ outputDir: DIR_REL, element: 'Unit' });
    check('maceFinal reads the checkpoint', fin.ok === true && fin.rows.length === 3,
        JSON.stringify(fin.rows.map((r) => r.n)));
    check('sizes above data_max are not listed',
        !fin.rows.some((r) => r.n === 5));
    const r2 = fin.rows.find((r) => r.n === 2);
    const r3 = fin.rows.find((r) => r.n === 3);
    const r4 = fin.rows.find((r) => r.n === 4);
    check('a converged run is done with its elapsed time',
        r2 && r2.status === 'done' && r2.elapsed_sec === 382.3
        && r2.retryable === false, JSON.stringify(r2));
    check('a failed run is failed and retryable with its error',
        r3 && r3.status === 'failed' && r3.retryable === true
        && /SCF diverged/.test(r3.error), JSON.stringify(r3));
    // The test host may have a real MACE pipeline running: a live process
    // means the current size is "retrying", a dead one means "interrupted".
    check('the size of the current run follows the live process state',
        r4 && (fin.running
            ? (r4.status === 'retrying' && r4.retryable === false)
            : (r4.status === 'interrupted' && r4.retryable === false))
        && r4.rung === 'restart_full_all'
        && r4.attempts === 1, JSON.stringify({ running: fin.running, r4 }));
    check('the current run is reported',
        fin.current && fin.current.n === 4 && fin.current.retry === true
        && fin.current.rung === 'restart_full_all', JSON.stringify(fin.current));
    check('not paused by default',
        fin.paused === false);
    check('the state stage and update time are passed',
        fin.stage === 'final_dft' && fin.updated_at === 1700000000);

    // 2) pause flag: create / report / remove, safe element names
    const on = procs.maceSetPause({ outputDir: DIR_REL, element: 'Fe_2', paused: true });
    const flag = path.join(OUT, 'mace_pause_Fe_2.flag');
    check('maceSetPause(true) creates the safe-named flag',
        on.ok && on.paused === true && fs.existsSync(flag), JSON.stringify(on));
    const pausedView = procs.maceFinal({ outputDir: DIR_REL, element: 'Fe_2' });
    check('maceFinal reports paused (no checkpoint for Fe/2 is still ok)',
        pausedView.ok === true && pausedView.paused === true
        && pausedView.rows.length === 0);
    const off = procs.maceSetPause({ outputDir: DIR_REL, element: 'Fe_2', paused: false });
    check('maceSetPause(false) removes the flag',
        off.ok && off.paused === false && !fs.existsSync(flag));
    check('a directory outside the project is refused',
        (() => {
            try {
                procs.maceSetPause({ outputDir: path.join('..', '..'), element: 'Cu', paused: true });
                return false;
            } catch (e) {
                return /inside the project/.test(String(e.message));
            }
        })());

    // 3) identical table data without any checkpoint file
    const none = procs.maceFinal({ outputDir: DIR_REL, element: 'Absent' });
    check('a missing checkpoint yields an empty table, not an error',
        none.ok === true && none.rows.length === 0 && none.paused === false);

    // 3b) legacy records: ok=true written after MAX_SCF without convergence
    const fdDir = path.join(LEGACY_OUT, 'dft_final', 'Unit');
    fs.mkdirSync(fdDir, { recursive: true });
    fs.writeFileSync(path.join(fdDir, 'Unit11_mace_n11_d00d.out'),
        '   64 OT DIIS     0.80E-01   20.0     1.0E-05   -10.0 -1.0E-06\n'
        + '   65 OT SD       0.80E-01   20.0     1.0E-05   -10.0 -1.0E-06\n'
        + ' *** SCF run NOT converged ***\n');
    fs.writeFileSync(path.join(fdDir, 'Unit12_mace_n12_cafe.json'),
        JSON.stringify({ scf_converged: true, scf_steps: 42 }));
    fs.writeFileSync(path.join(fdDir, 'Unit13_mace_n13_beef.json'),
        JSON.stringify({ scf_converged: false, scf_steps: null }));
    fs.writeFileSync(path.join(fdDir, 'Unit13_mace_n13_beef.out'),
        '  199 OT SD       0.80E-01   20.0     3.0E-05   -625.0 -3.0E-06\n'
        + '  200 OT SD       0.80E-01   20.0     3.0E-05   -625.0 -3.0E-06\n'
        + ' *** SCF run NOT converged ***\n');
    fs.writeFileSync(path.join(LEGACY_OUT, 'mace_state_Unit.json'), JSON.stringify({
        complete: false, stage: 'final_dft', data_max: 14, updated_at: 1700000001,
        results: {
            11: { geometry: [[0, 0, 0]], final: { ok: true, n: 11, elapsed_sec: 90 } },
            12: { geometry: [[0, 0, 0]], final: { ok: true, n: 12, elapsed_sec: 100 } },
            13: { geometry: [[0, 0, 0]], final: {
                ok: true, n: 13, elapsed_sec: 3200, scf_steps: 200 } },
            14: { geometry: [[0, 0, 0]], final: {
                ok: true, n: 14, elapsed_sec: 50, scf_converged: true } },
        },
    }));
    const legacy = procs.maceFinal({
        outputDir: path.join('logs', path.basename(LEGACY_OUT)), element: 'Unit' });
    const l11 = legacy.rows.find((r) => r.n === 11);
    const l12 = legacy.rows.find((r) => r.n === 12);
    const l13 = legacy.rows.find((r) => r.n === 13);
    const l14 = legacy.rows.find((r) => r.n === 14);
    check('a legacy record whose CP2K log says NOT converged is failed',
        l11 && l11.status === 'failed' && l11.retryable === true
        && /did not converge \(65 steps\)/.test(l11.error), JSON.stringify(l11));
    check('a legacy record whose project JSON is converged stays done',
        l12 && l12.status === 'done' && l12.retryable === false, JSON.stringify(l12));
    check('a legacy ok=true after MAX_SCF is shown as failed with Retry',
        l13 && l13.status === 'failed' && l13.retryable === true
        && /did not converge \(200 steps\)/.test(l13.error), JSON.stringify(l13));
    check('a new-format converged record is not re-read from files',
        l14 && l14.status === 'done' && l14.retryable === false, JSON.stringify(l14));

    // 3c) a pending size shows the live CP2K step of its newest .out
    const stepFd = path.join(STEP_OUT, 'dft_final', 'Unit');
    fs.mkdirSync(stepFd, { recursive: true });
    fs.writeFileSync(path.join(stepFd, 'Unit2_mace_n2_deadbeef.inp'),
        '&GLOBAL\n  PROJECT Unit2_mace_n2_deadbeef\n&END GLOBAL\n'
        + '&FORCE_EVAL\n  &DFT\n    &SCF\n      MAX_SCF 200\n    &END SCF\n'
        + '  &END DFT\n&END FORCE_EVAL\n');
    fs.writeFileSync(path.join(stepFd, 'Unit2_mace_n2_deadbeef.out'),
        '  49 OT DIIS     0.80E-01   20.0     2.0E-05   -10.0 -1.0E-06\n'
        + '  50 OT SD       0.80E-01   20.0     1.5E-05   -10.0 -1.0E-06\n');
    fs.writeFileSync(path.join(STEP_OUT, 'mace_state_Unit.json'), JSON.stringify({
        complete: false, stage: 'final_dft', data_max: 3, updated_at: 1700000002,
        results: {
            1: { geometry: [[0, 0, 0]] },
            2: { geometry: [[0, 0, 0]] },
            3: { geometry: [[0, 0, 0]],
                 final: { ok: true, elapsed_sec: 10, scf_converged: true } },
        },
    }));
    const stepped = procs.maceFinal({
        outputDir: path.join('logs', path.basename(STEP_OUT)), element: 'Unit' });
    const s1 = stepped.rows.find((r) => r.n === 1);
    const s2 = stepped.rows.find((r) => r.n === 2);
    const s3 = stepped.rows.find((r) => r.n === 3);
    check('a pending size without CP2K output has no step number',
        s1 && s1.status === 'pending' && s1.scf_step === null
        && s1.scf_max === null, JSON.stringify(s1));
    check('a pending size reports the last CP2K step and MAX_SCF',
        s2 && s2.status === 'pending' && s2.scf_step === 50
        && s2.scf_max === 200, JSON.stringify(s2));
    check('a done size does not re-read the output for a step',
        s3 && s3.status === 'done' && s3.scf_step === null
        && s3.scf_max === null, JSON.stringify(s3));

    // 4) retry while a pipeline runs: queued request file, not a second process
    const logDir = path.join(ROOT, 'logs', 'processes');
    fs.mkdirSync(logDir, { recursive: true });
    const fakeLog = path.join(logDir, 'mace-final-unit-fake-' + process.pid + '.log');
    try {
        fs.writeFileSync(fakeLog,
            '\n=== 2026-12-28T00:00:00.000Z start: python3 mace_pipeline/run_mace.py --element Unit\n');
    } catch (e) { /* the child is still adopted, just without a dedicated log */ }
    const child = spawn('python3', ['-c', 'import time; time.sleep(120)',
        'mace_pipeline/run_mace.py', '--element', 'Unit'],
        { detached: true, stdio: 'ignore' });
    child.on('error', () => {
        console.log('  SKIP no python3 to start a fake MACE');
        try { fs.unlinkSync(fakeLog); } catch (e) { /* none */ }
        cleanup();
        process.exitCode = 0;
        process.exit();
    });

    function stopChild() {
        try { process.kill(-child.pid, 'SIGKILL'); } catch (e) { /* gone */ }
        try { child.kill('SIGKILL'); } catch (e) { /* gone */ }
        try { fs.unlinkSync(fakeLog); } catch (e) { /* none */ }
    }

    const started = Date.now();
    (function waitForAdoption() {
        const rec = procs.list().find((r) => r.pid === child.pid);
        if (!rec) {
            if (Date.now() - started > 8000) {
                check('the fake MACE process is adopted', false, 'not adopted in 8 s');
                stopChild();
                finish();
                return;
            }
            setTimeout(waitForAdoption, 250);
            return;
        }
        check('the fake MACE process is adopted', true);
        const before = procs.list().filter((r) => r.kind === 'mace'
            && procs.isAlive(r.pid)).length;
        const r1 = procs.maceRetry({ outputDir: DIR_REL, element: 'Unit', n: 3 });
        const reqFile = path.join(OUT, 'mace_retry_Unit.json');
        const queued1 = JSON.parse(fs.readFileSync(reqFile, 'utf8'));
        check('a retry during a running pipeline is queued, not started',
            r1.ok === true && r1.queued === true && r1.started === undefined
            && Array.isArray(queued1.sizes) && queued1.sizes.join(',') === '3',
            JSON.stringify(r1));
        const r2q = procs.maceRetry({ outputDir: DIR_REL, element: 'Unit', n: 4 });
        const queued2 = JSON.parse(fs.readFileSync(reqFile, 'utf8'));
        check('a second retry merges and sorts the queue',
            r2q.ok === true && r2q.queued === true
            && queued2.sizes.join(',') === '3,4', JSON.stringify(queued2));
        check('no second MACE process was spawned for a queued retry',
            procs.list().filter((r) => r.kind === 'mace'
                && procs.isAlive(r.pid)).length === before,
            `${before} before, now ${
                procs.list().filter((r) => r.kind === 'mace' && procs.isAlive(r.pid)).length}`);
        const bad = (() => {
            try {
                procs.maceRetry({ outputDir: DIR_REL, element: 'Unit' });
                return false;
            } catch (e) {
                return /no size/.test(String(e.message));
            }
        })();
        check('a retry without a size is refused', bad);
        const badEl = (fn) => {
            try { fn(); return false; } catch (e) {
                return /invalid system name/.test(String(e.message));
            }
        };
        check('maceFinal refuses a path-like element ("..")',
            badEl(() => procs.maceFinal({ outputDir: DIR_REL, element: '..' })));
        check('maceRetry refuses a path-like element ("..")',
            badEl(() => procs.maceRetry({ outputDir: DIR_REL, element: '..', n: 3 })));
        check('maceSetPause refuses a slash in the element ("Fe/2")',
            badEl(() => procs.maceSetPause({ outputDir: DIR_REL, element: 'Fe/2',
                paused: true })));
        stopChild();
        finish();
    }());
} catch (e) {
    check('the test itself runs', false, String(e && e.stack || e));
    finish();
}
