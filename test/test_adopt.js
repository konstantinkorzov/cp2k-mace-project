#!/usr/bin/env node
'use strict';

/**
 * Regression test: a role started outside the panel is visible and stoppable.
 *
 * `MASTER_PASSWORD=... WORKER_PASSWORD=... ./run.sh -d` starts the panel first
 * and the roles right after it, so at the panel's own startup /proc has nothing
 * to adopt. The list used to show those roles as "started outside the panel -
 * can be stopped only from the terminal", with no Stop button. The panel now
 * rescans /proc on every refresh (rate-limited) and adopts them.
 *
 * The test starts a process that looks like a worker (its argv names
 * src/worker/template_worker.py), checks that procs.list() adopts it as external and
 * that procs.stop() kills it. No project state is left behind.
 *
 *   node test/test_adopt.js
 */

const { spawn } = require('child_process');
const procs = require('../src/webserver/procs.js');

let failures = 0;
function check(name, cond, detail) {
    if (cond) {
        console.log(`  PASS ${name}`);
    } else {
        failures += 1;
        console.log(`  FAIL ${name}${detail ? ' - ' + detail : ''}`);
    }
}

const NAME = 'adopted-test';
// Executed by python3; the extra argv makes it look like a worker to /proc.
const argv = ['-c', 'import time; time.sleep(120)',
    'src/worker/template_worker.py', '--name', NAME, '--reward-address', 'dft1q']; 

function finish() {
    process.exitCode = failures ? 1 : 0;
    console.log(failures ? `FAILED (${failures})` : 'OK');
}

const child = spawn('python3', argv, { detached: true, stdio: 'ignore' });
let exited = false;
child.on('exit', () => { exited = true; });
child.on('error', () => {
    console.log('  SKIP no python3 to start a fake role');
    process.exitCode = 0;
});

const started = Date.now();
(function waitForAdoption() {
    const rec = procs.list().find((r) => r.pid === child.pid);
    if (!rec) {
        if (Date.now() - started > 8000) {
            check('a role started outside the panel appears in the list', false,
                  'not adopted in 8 s');
            try { process.kill(child.pid, 'SIGKILL'); } catch (e) { /* gone */ }
            finish();
            return;
        }
        setTimeout(waitForAdoption, 250);
        return;
    }
    check('a role started outside the panel appears in the list', true);
    check('it is marked external (Start dialogs still own the password)',
          rec.external === true && rec.adopted === true, JSON.stringify(rec));
    check('its name comes from --name', rec.name === NAME, rec.name);
    procs.stop(rec.id);
    const deadline = Date.now() + 5000;
    (function waitForExit() {
        if (exited) {
            check('Stop from the panel kills it', procs.list().every((r) => r.pid !== child.pid));
            finish();
            return;
        }
        if (Date.now() > deadline) {
            check('Stop from the panel kills it', false, 'still alive after 5 s');
            try { process.kill(child.pid, 'SIGKILL'); } catch (e) { /* gone */ }
            finish();
            return;
        }
        setTimeout(waitForExit, 200);
    }());
}());
