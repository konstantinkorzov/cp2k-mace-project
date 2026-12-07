#!/usr/bin/env node
'use strict';

/**
 * Regression test for the panel's process liveness check.
 *
 * Bug (2026-12-07): a worker killed while its parent panel was gone stays a
 * zombie. process.kill(pid, 0) reports it alive, so the panel showed the
 * worker as running and the Stop button did nothing (a zombie cannot be
 * killed). isAlive must treat Z/X as dead.
 *
 * A real zombie is made with python3: fork, the child exits, the parent does
 * not reap it for a moment - then it reaps and exits, so the test leaves no
 * zombie behind. No project state is touched.
 *
 *   node test/test_pidstate.js
 */

const fs = require('fs');
const os = require('os');
const path = require('path');
const { spawn } = require('child_process');

const pidstate = require('../src/webserver/pidstate.js');

let failures = 0;
function check(name, cond, detail) {
    if (cond) {
        console.log(`  PASS ${name}`);
    } else {
        failures += 1;
        console.log(`  FAIL ${name}${detail ? ' - ' + detail : ''}`);
    }
}

check('this process is alive', pidstate.alive(process.pid) === true);
check('a missing pid is not alive', pidstate.alive(999999) === false);
check('pid 0 / null are rejected', pidstate.alive(0) === false && pidstate.alive(null) === false);

const PY = String.raw`
import os, sys, time
pid = os.fork()
if pid == 0:
    os._exit(0)
sys.stdout.write(str(pid) + "\n")
sys.stdout.flush()
time.sleep(1.5)          # the child is a zombie for this long
os.waitpid(pid, 0)       # reap it: the test leaves no zombie behind
`;

const script = path.join(os.tmpdir(), 'pidstate_zombie_' + process.pid + '.py');
fs.writeFileSync(script, PY);

const py = spawn('python3', [script], { stdio: ['ignore', 'pipe', 'pipe'] });
let out = '';
let done = false;
let zombieSeen = false;

function finish() {
    if (done) return;
    done = true;
    try { fs.unlinkSync(script); } catch (e) { /* already gone */ }
    process.exitCode = failures ? 1 : 0;
    console.log(failures ? `FAILED (${failures})` : 'OK');
}

py.on('error', () => {
    console.log('  SKIP no python3 to create a zombie');
    process.exitCode = 0;
});

py.stdout.on('data', (chunk) => {
    out += String(chunk);
    const m = out.match(/^(\d+)\s*$/m);
    if (!m) return;
    const zombie = Number(m[1]);
    // Wait for the child to actually die (state Z), then check the panel's view.
    const deadline = Date.now() + 2000;
    (function poll() {
        const state = pidstate.processState(zombie);
        if (state === 'Z') {
            zombieSeen = true;
            check('a zombie is not alive', pidstate.alive(zombie) === false,
                  'state=' + state);
            check('state letter is Z', state === 'Z', 'state=' + state);
            // The parent reaps it after 1.5 s: the pid must go away for good.
            setTimeout(() => {
                check('after the parent reaps it the pid is gone',
                      pidstate.alive(zombie) === false);
                finish();
            }, 1800);
            return;
        }
        if (Date.now() > deadline) {
            check('a zombie is not alive', false, 'state=' + (state || 'unknown'));
            finish();
            return;
        }
        setTimeout(poll, 50);
    }());
});

py.on('exit', () => {
    if (!done && !zombieSeen) {
        check('python3 created a zombie', false, 'no pid on stdout');
        finish();
    }
});
