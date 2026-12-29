#!/usr/bin/env node
'use strict';

/**
 * The panel reads the worker's own status file to show the element.
 *
 * A worker has no port to ask: it writes logs/workers/status/<pid>.json (see
 * src/dftnet/worker/status.py), and the panel reads it by the pid on the card.
 * The reader must accept that file, refuse one written for another pid, and
 * pass only whitelisted, trimmed fields - the file is local, but it must not
 * become a way to put arbitrary text on the page.
 *
 *   node test/test_worker_card.js
 */

const fs = require('fs');
const os = require('os');
const path = require('path');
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

// logs/ belongs to root inside the container: the test writes to its own
// directory through the same reader the panel uses.
const DIR = fs.mkdtempSync(path.join(os.tmpdir(), 'worker-card-'));
const FILE = path.join(DIR, process.pid + '.json');

function writeStatus(obj) {
    fs.mkdirSync(DIR, { recursive: true });
    fs.writeFileSync(FILE, JSON.stringify(obj));
}

try {
    writeStatus({
        pid: process.pid, state: 'working', element: 'Cu',
        potential: 'GTH-PBE-q11', n_atoms: 5, dim: 3, struct_id: 't00042',
        master: 'http://127.0.0.1:8000', started_at: 123.5, updated_at: 124.5,
    });
    const st = procs.readWorkerStatus(process.pid, DIR);
    check('the file of this pid is read', Boolean(st));
    check('state and element are passed through',
        Boolean(st) && st.state === 'working' && st.element === 'Cu',
        JSON.stringify(st));
    check('numbers stay numbers', Boolean(st) && st.n_atoms === 5 && st.dim === 3);
    check('the task id and master are kept',
        Boolean(st) && st.struct_id === 't00042'
        && st.master === 'http://127.0.0.1:8000');

    writeStatus({ pid: process.pid, state: 'working',
        element: 'x'.repeat(200) });
    const long = procs.readWorkerStatus(process.pid, DIR);
    check('long text is trimmed to 64 characters',
        Boolean(long) && long.element.length === 64,
        long && String(long.element.length));

    writeStatus({ pid: process.pid, state: 'weird' });
    const odd = procs.readWorkerStatus(process.pid, DIR);
    check('an unknown state reads as idle', Boolean(odd) && odd.state === 'idle');

    writeStatus({ pid: 1, state: 'working', element: 'Au' });
    check('a file written for another pid is refused',
        procs.readWorkerStatus(process.pid, DIR) === null);

    fs.unlinkSync(FILE);
    check('a missing file is null',
        procs.readWorkerStatus(process.pid, DIR) === null);
} finally {
    try { fs.unlinkSync(FILE); } catch (e) { /* already gone */ }
    try { fs.rmdirSync(DIR); } catch (e) { /* not empty or gone */ }
}

// Log discovery: the start line of a reused log lies past the first 4 KB, and
// an older log must not win over the newest matching one.
{
    const dir = path.join(procs.ROOT, 'logs', 'processes');
    fs.mkdirSync(dir, { recursive: true });
    const oldFile = path.join(dir, '__zz_old.log');
    const newFile = path.join(dir, '__zz_new.log');
    try {
        fs.writeFileSync(oldFile, 'AAA src/worker/template_worker.py --name test --element-filter Ag\n');
        fs.writeFileSync(newFile, 'old content of another run\n'.repeat(400)
            + 'AAA src/worker/template_worker.py --name test --element-filter Cu\n');
        const now = Date.now() / 1000;
        fs.utimesSync(oldFile, now - 3600, now - 3600);
        fs.utimesSync(newFile, now, now);
        const found = procs.guessLog(['AAA', 'src/worker/template_worker.py']);
        check('guessLog searches the whole file and picks the newest log',
            Boolean(found) && found.name === '__zz_new.log',
            found && found.name);
    } finally {
        try { fs.unlinkSync(oldFile); } catch (e) { /* none */ }
        try { fs.unlinkSync(newFile); } catch (e) { /* none */ }
    }
}

// CP2K log separation: the Worker tab must not pick the master's verification
// output (results/<element>/master_cp2k/*.out) even when it is newer.
{
    const base = fs.mkdtempSync(path.join(procs.ROOT, '__tmp_cp2k_logs_'));
    try {
        const dir = path.join(base, 'Cu');
        fs.mkdirSync(path.join(dir, 'master_cp2k'), { recursive: true });
        const workerOut = path.join(dir, 'Cu12_worker.out');
        const masterOut = path.join(dir, 'master_cp2k', 'peer_635.out');
        fs.writeFileSync(workerOut, 'worker cp2k\n');
        fs.writeFileSync(masterOut, 'master verify cp2k\n');
        const now = Date.now() / 1000;
        fs.utimesSync(workerOut, now - 600, now - 600);
        fs.utimesSync(masterOut, now, now);
        const workerView = procs.latestCp2kLog(base, 4096,
            { exclude: ['master_cp2k'] });
        const masterView = procs.latestCp2kLog(base, 4096,
            { subdir: 'master_cp2k' });
        const both = procs.latestCp2kLog(base, 4096);
        check('the worker CP2K log ignores master_cp2k even when newer',
            Boolean(workerView.file)
            && path.basename(workerView.file) === 'Cu12_worker.out',
            workerView.file);
        check('the master CP2K log reads master_cp2k only',
            Boolean(masterView.file)
            && path.basename(masterView.file) === 'peer_635.out',
            masterView.file);
        check('without a filter the newest .out is still picked',
            Boolean(both.file) && path.basename(both.file) === 'peer_635.out',
            both.file);
    } finally {
        try { fs.rmSync(base, { recursive: true, force: true }); }
        catch (e) { /* none */ }
    }
}

// The filter shown in the Worker tab must be the filter of the LIVE process
// (argv), not the default Cu: the panel registry used to lose elementFilter
// when the panel restarted while the worker still ran --element-filter Ag.
function sleepMs(ms) {
    Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, ms);
}
const fake = spawn('python3', ['-c', 'import time; time.sleep(30)',
    'src/worker/template_worker.py', '--name', 'filter-test',
    '--reward-address', 'dft1test', '--element-filter', 'Ag'],
    { detached: true, stdio: 'ignore' });
try {
    let waited = 0;
    while (!fs.existsSync(`/proc/${fake.pid}/cmdline`) && waited < 2000) {
        sleepMs(10);
        waited += 10;
    }
    check('the live worker filter is read from its command line',
        procs.workerFilterOf({ pid: fake.pid }) === 'Ag',
        procs.workerFilterOf({ pid: fake.pid }));
    check('the saved record is the fallback when /proc is gone',
        procs.workerFilterOf({ pid: 999999999, elementFilter: 'Fe' }) === 'Fe');
    check('no filter means any element',
        procs.workerFilterOf({ pid: 999999999 }) === '');
} finally {
    try { process.kill(-fake.pid, 'SIGKILL'); } catch (e) { /* gone */ }
    try { fake.kill('SIGKILL'); } catch (e) { /* gone */ }
}

console.log(failures ? `FAILED (${failures})` : 'OK');
process.exitCode = failures ? 1 : 0;
