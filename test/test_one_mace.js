#!/usr/bin/env node
'use strict';

/**
 * One MACE pipeline per panel - enforced by the server, not only by the page.
 *
 * Two concurrent run_mace.py processes write the same checkpoints and logs
 * under mace_output/ and overwrite each other's results. startMace() now
 * refuses a second start while any live MACE pipeline is seen (panel-started
 * or adopted from /proc), and the page disables Start.
 *
 * The fake child's argv mentions mace_pipeline/run_mace.py so the panel adopts
 * it from /proc; its own temporary log file keeps it from taking the id of a
 * real mace-N.log. startMace() is called with an INVALID element: the refusal
 * must be the "already running" one, not the argument error; and a broken
 * guard still cannot spawn a real pipeline because the element check fails.
 *
 *   node test/test_one_mace.js
 */

const fs = require('fs');
const path = require('path');
const { spawn } = require('child_process');
const procs = require('../src/webserver/procs.js');

const ROOT = path.join(__dirname, '..');
const FAKE_LOG = path.join(ROOT, 'logs', 'processes', 'mace-guard-test.log');
const FAKE_ID = 'mace-guard-test';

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
    try { procs.stop(FAKE_ID); } catch (e) { /* not adopted or already gone */ }
    try { fs.unlinkSync(FAKE_LOG); } catch (e) { /* no temp log */ }
}

function finish() {
    cleanup();
    process.exitCode = failures ? 1 : 0;
    console.log(failures ? `FAILED (${failures})` : 'OK');
    process.exit();
}

try {
    fs.mkdirSync(path.dirname(FAKE_LOG), { recursive: true });
    fs.writeFileSync(FAKE_LOG,
        '\n=== 2026-12-23T00:00:00.000Z start: python3 mace_pipeline/run_mace.py --element Cu\n');
} catch (e) { /* the panel still sees the child, just without a dedicated log */ }

const child = spawn('python3', ['-c', 'import time; time.sleep(120)',
    'mace_pipeline/run_mace.py', '--element', 'Cu'],
    { detached: true, stdio: 'ignore' });

child.on('error', () => {
    console.log('  SKIP no python3 to start a fake MACE');
    cleanup();
    process.exitCode = 0;
    process.exit();
});

function stopChild() {
    try { process.kill(-child.pid, 'SIGKILL'); } catch (e) { /* already gone */ }
    try { child.kill('SIGKILL'); } catch (e) { /* already gone */ }
}

const started = Date.now();
(function waitForAdoption() {
    const rec = procs.list().find((r) => r.pid === child.pid);
    if (!rec) {
        if (Date.now() - started > 8000) {
            check('a MACE started outside the panel is seen', false,
                'not adopted in 8 s');
            stopChild();
            finish();
            return;
        }
        setTimeout(waitForAdoption, 250);
        return;
    }
    check('a MACE started outside the panel is seen', true);
    const running = procs.maceRunning();
    check('maceRunning() names a live MACE',
        Boolean(running) && running.kind === 'mace' && procs.isAlive(running.pid),
        JSON.stringify(running && { id: running.id, pid: running.pid }));
    try {
        procs.startMace({ element: 'bad element!' });
        check('a second MACE is refused', false, 'startMace resolved');
    } catch (e) {
        const msg = String((e && e.message) || e);
        check('a second MACE is refused', /already running/.test(msg), msg);
        check('the refusal comes before the argument check',
            !/invalid system name/.test(msg), msg);
    }
    // macePlan reports an unfinished checkpoint so the panel can warn/resume.
    const stateFile = path.join(ROOT, 'logs', 'mace_state_UnitTest.json');
    try {
        fs.mkdirSync(path.dirname(stateFile), { recursive: true });
        fs.writeFileSync(stateFile, JSON.stringify({
            complete: false, stage: 'search', results: { 2: {} },
            updated_at: 1,
        }));
        const plan = procs.macePlan({ outputDir: 'logs', element: 'UnitTest' });
        check('macePlan sees an unfinished checkpoint',
            plan.ok && plan.resumable === true && plan.stage === 'search'
            && plan.results === 1, JSON.stringify(plan));
        fs.unlinkSync(stateFile);
        const none = procs.macePlan({ outputDir: 'logs', element: 'UnitTest' });
        check('macePlan reports no resumable checkpoint when absent',
            none.ok && none.resumable === false, JSON.stringify(none));
    } catch (e) {
        try { fs.unlinkSync(stateFile); } catch (err) { /* none */ }
        check('macePlan checkpoint check runs', false, String(e));
    }
    stopChild();
    finish();
}());
