#!/usr/bin/env node
'use strict';

/**
 * One master per panel - enforced by the server, not only by the page.
 *
 * Two masters on one page meant two chains, two ports and one Element select
 * that silently rewrote src/config.json under a live master. The panel now
 * locks Element, Port and Settings while a master runs (test_panel_boot.js
 * checks the page) and refuses the second start here, in startMaster(), so a
 * stale tab or a role started from the CLI cannot slip past the lock.
 *
 * The test starts a process whose argv looks like a master (as run.sh does),
 * lets the panel adopt it from /proc, and calls startMaster() with an EMPTY
 * reward address: the refusal must be the "already running" one, not the
 * address error. An empty address cannot spawn a real master, so a broken guard
 * fails here instead of leaving a second chain behind.
 *
 *   node test/test_one_master.js
 */

const { spawn } = require('child_process');
const procs = require('../src/webserver/procs.js');

let failures = 0;

function check(name, cond, detail) {
    if (cond) {
        console.log('  PASS ' + name);
    } else {
        failures += 1;
        console.log('  FAIL ' + name + (detail ? ' - ' + detail : ''));
    }
}

function finish() {
    process.exitCode = failures ? 1 : 0;
    console.log(failures ? `FAILED (${failures})` : 'OK');
    process.exit();
}

// A master may already be live on this box (a real node). masterRunning()
// names THE live master, so the expected pid is that one when it exists;
// the fake child still has to be adopted (checked below) and the refusal
// must still be the "already running" one.
const before = procs.masterRunning();
const child = spawn('python3', ['-c', 'import time; time.sleep(120)',
    'src/master/main.py', '--port', '8099',
    '--results-dir', 'results-guard-test'], { detached: true, stdio: 'ignore' });

child.on('error', () => {
    console.log('  SKIP no python3 to start a fake master');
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
            check('a master started outside the panel is seen', false,
                'not adopted in 8 s');
            stopChild();
            finish();
            return;
        }
        setTimeout(waitForAdoption, 250);
        return;
    }
    check('a master started outside the panel is seen', true);
    const running = procs.masterRunning();
    const expectedPid = before ? before.pid : child.pid;
    check('masterRunning() names the live master',
        Boolean(running) && running.pid === expectedPid,
        JSON.stringify(running && running.port)
            + ' expected pid ' + expectedPid);

    procs.startMaster({}).then(
        () => {
            check('a second master is refused', false, 'startMaster resolved');
            stopChild();
            finish();
        },
        (e) => {
            const msg = String((e && e.message) || e);
            check('a second master is refused', /already running/.test(msg), msg);
            check('the refusal comes before the address check',
                !/reward address/.test(msg), msg);
            stopChild();
            finish();
        });
}());
