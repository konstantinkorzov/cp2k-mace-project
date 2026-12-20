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
    groupKillTest().then(subtreeTest).then(() => {
        process.exitCode = failures ? 1 : 0;
        console.log(failures ? `FAILED (${failures})` : 'OK');
    });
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

py.on('close', () => {
    if (!done && !zombieSeen) {
        check('python3 created a zombie', false, 'no pid on stdout');
        finish();
    }
});

/*
 * Bug (2026-12-08): the panel's Stop killed only the worker/master, so a CP2K
 * it had started kept running untracked. With PID 1 = `sleep infinity` that
 * orphan became a zombie for ever (`--init` is the other half of the fix).
 * A master/worker is now a process-group leader (`detached: true`) and
 * pidstate.signalTree signals the group. The leader below forks a child and
 * reports REAPED only when that child got the same signal and was reaped by
 * its own parent - so this check leaves no zombie behind even when it fails.
 */
const PY_GROUP = String.raw`
import os, signal, sys, time
child = os.fork()
if child == 0:                     # default SIGTERM: dies with the group
    time.sleep(300)
    os._exit(0)
def stop(*_):
    time.sleep(0.3)                # the child received the same signal
    pid, _st = os.waitpid(child, os.WNOHANG)
    # os.write + os._exit: the signal may arrive while the main thread holds
    # the stdout buffer lock inside print("READY"); a reentrant print() raises
    # RuntimeError and the test loses its verdict (audit 2026-12-20, A-3).
    if pid == child:
        os.write(1, b"REAPED\n")
        os._exit(0)
    os.write(1, b"ALIVE\n")        # only the parent was signalled
    os.kill(child, signal.SIGKILL)
    os.waitpid(child, 0)
    os._exit(1)
signal.signal(signal.SIGTERM, stop)
print("READY", flush=True)
time.sleep(300)
`;

function groupKillTest() {
    return new Promise((resolve) => {
        const file = path.join(os.tmpdir(), 'pidstate_group_' + process.pid + '.py');
        fs.writeFileSync(file, PY_GROUP);
        const group = spawn('python3', [file], {
            detached: true, stdio: ['ignore', 'pipe', 'pipe'],
        });
        let text = '';
        let sent = false;
        let verdict = false;
        const done = (why) => {
            clearTimeout(timer);
            try { fs.unlinkSync(file); } catch (e) { /* already gone */ }
            if (why) check('a stopped worker takes its CP2K with it', false, why);
            resolve();
        };
        const timer = setTimeout(() => {
            try { pidstate.signalTree(group.pid, 'SIGKILL'); } catch (e) { /* gone */ }
            done('timed out');
        }, 8000);
        group.on('error', () => {
            console.log('  SKIP no python3 for the group test');
            done();
        });
        group.stdout.on('data', (chunk) => {
            text += String(chunk);
            if (!sent && text.includes('READY')) {
                sent = true;
                check('signalTree reaches the whole process group',
                      pidstate.signalTree(group.pid, 'SIGTERM') === true);
            }
            if (!verdict && (text.includes('REAPED') || text.includes('ALIVE'))) {
                verdict = true;
                check('a stopped worker takes its CP2K with it',
                      text.includes('REAPED'), text.trim());
            }
        });
        // 'close' fires after the stdio streams are closed, so the last
        // stdout chunk (REAPED) cannot lose a race with 'exit' (A-3).
        group.on('close', () => {
            if (!verdict && text.includes('REAPED')) {
                verdict = true;
                check('a stopped worker takes its CP2K with it', true);
            }
            if (!verdict) done('the leader exited without a verdict: ' + text.trim());
            else done();
        });
    });
}

check('signalTree on a missing pid delivers nothing',
      pidstate.signalTree(999999, 'SIGTERM') === false);

/*
 * A role started outside the panel (run.sh) is not a process-group leader, so
 * -pid gives ESRCH. signalTree must still take its children down: a worker's
 * CP2K is its child, and an orphaned CP2K burns a core for hours. The leader
 * here forks a child and both must die from one SIGTERM.
 */
const PY_TREE = String.raw`
import os, sys, time
child = os.fork()
if child == 0:
    time.sleep(300)
    os._exit(0)
print(os.getpid(), child, flush=True)
time.sleep(300)
`;

function subtreeTest() {
    return new Promise((resolve) => {
        const file = path.join(os.tmpdir(), 'pidstate_tree_' + process.pid + '.py');
        fs.writeFileSync(file, PY_TREE);
        const tree = spawn('python3', [file], { stdio: ['ignore', 'pipe', 'pipe'] });
        let out = '';
        let sent = false;
        let pids = null;
        const done = (why) => {
            clearTimeout(timer);
            try { fs.unlinkSync(file); } catch (e) { /* already gone */ }
            if (why) check('subtree: a role started outside the panel is stoppable', false, why);
            resolve();
        };
        const timer = setTimeout(() => {
            try { process.kill(tree.pid, 'SIGKILL'); } catch (e) { /* gone */ }
            done('timed out: ' + out.trim());
        }, 8000);
        tree.on('error', () => { console.log('  SKIP no python3 for the subtree test'); done(); });
        tree.stdout.on('data', (chunk) => {
            out += String(chunk);
            if (sent) return;
            const m = out.match(/(\d+)\s+(\d+)/);
            if (!m) return;
            sent = true;
            pids = { parent: Number(m[1]), child: Number(m[2]) };
            check('subtree: signalTree without a group reports delivery',
                  pidstate.signalTree(pids.parent, 'SIGTERM') === true);
            setTimeout(() => {
                check('subtree: the child of a stopped role is dead',
                      pidstate.alive(pids.child) === false,
                      'child pid ' + pids.child);
                check('subtree: the role itself is dead',
                      pidstate.alive(pids.parent) === false);
                done();
            }, 1200);
        });
        tree.on('close', () => { if (!sent) done('the leader exited without pids'); });
    });
}
