'use strict';

/**
  * Process liveness with zombie detection.
  *
  * process.kill(pid, 0) answers "alive" for a zombie too: the kernel keeps
  * /proc/<pid> until the parent calls wait(). The panel's Stop button then
  * does nothing - a zombie cannot be killed, only reaped - and the row keeps
  * saying "running". The container's PID 1 is `sleep infinity`, which never
  * reaps, so a worker orphaned by a panel restart ends up exactly like that.
  *
  * The state letter lives in /proc/<pid>/stat: "pid (comm) S ...". comm may
  * contain spaces and parentheses, so take the letter after the LAST ')'.
 */

const fs = require('fs');

const DEAD_STATES = new Set(['Z', 'X', 'x']);

/** Linux process state letter (R, S, D, T, t, Z, X, x); '' when unknown. */
function processState(pid) {
    try {
        const stat = fs.readFileSync('/proc/' + pid + '/stat', 'utf8');
        const rp = stat.lastIndexOf(')');
        return rp >= 0 ? stat.slice(rp + 2, rp + 3) : '';
    } catch (e) {
        return '';
    }
}

/** Is pid a live process that can still be signalled (not a zombie)? */
function alive(pid) {
    if (!pid || !Number.isInteger(pid)) return false;
    try {
        process.kill(pid, 0);
    } catch (e) {
        if (!e || e.code !== 'EPERM') return false;   // ESRCH: gone
    }
    let stat;
    try {
        stat = fs.readFileSync('/proc/' + pid + '/stat', 'utf8');
    } catch (e) {
        // No /proc entry: the process went away between the two calls, or
        // there is no /proc at all (not Linux). Do not guess "alive" then.
        if (!e || e.code === 'ENOENT') return !fs.existsSync('/proc');
        return true;
    }
    const rp = stat.lastIndexOf(')');
    const state = rp >= 0 ? stat.slice(rp + 2, rp + 3) : '';
    return !DEAD_STATES.has(state);
}

module.exports = { processState, alive, DEAD_STATES };
