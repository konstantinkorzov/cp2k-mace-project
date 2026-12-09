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

console.log(failures ? `FAILED (${failures})` : 'OK');
process.exitCode = failures ? 1 : 0;
