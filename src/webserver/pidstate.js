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

/**
  * Signal the process group of a child started with `detached: true`.
  *
  * A master/worker is a session leader, so the CP2K it starts is in the same
  * group. Signalling only the parent left CP2K orphaned: it kept burning CPU
  * with nobody tracking it and, when the container's PID 1 is `sleep infinity`
  * (no wait()), it stayed a zombie for ever. Records written by an older panel
  * are not group leaders: -pid gives ESRCH and the pid itself is signalled.
  *
  * Returns true when the signal was delivered to something.
  */
function signalTree(pid, signal) {
    if (!pid || !Number.isInteger(pid)) return false;
    if (process.platform !== 'win32') {
        try {
            process.kill(-pid, signal);
            return true;
        } catch (e) {
            if (e && e.code === 'EPERM') return false;
            if (e && e.code !== 'ESRCH') throw e;
        }
    }
    // Not a group leader (a role started by run.sh/container_start.sh, not by
    // the panel): kill the pid and every process below it - the CP2K a worker
    // runs is its child, and leaving it behind burned CPU for hours.
    const tree = subtree(pid);
    if (!tree.length) {
        try {
            process.kill(pid, signal);
            return true;
        } catch (e) {
            return false;
        }
    }
    for (const child of tree.reverse()) {
        try {
            process.kill(child, signal);
        } catch (e) {
            // ESRCH: already gone; anything else must not break the Stop
        }
    }
    return true;
}

/** The pid and all its descendants, from /proc/<pid>/stat (ppid). */
function subtree(pid) {
    if (!fs.existsSync('/proc/' + pid)) return [];   // gone (or no /proc at all)
    const children = new Map();
    let names = [];
    try {
        names = fs.readdirSync('/proc');
    } catch (e) {
        return [];
    }
    for (const name of names) {
        if (!/^\d+$/.test(name)) continue;
        const kid = Number(name);
        let stat;
        try {
            stat = fs.readFileSync('/proc/' + kid + '/stat', 'utf8');
        } catch (e) {
            continue;
        }
        const rp = stat.lastIndexOf(')');
        if (rp < 0) continue;
        const parent = parseInt(stat.slice(rp + 2).split(' ')[1], 10);
        if (!Number.isInteger(parent)) continue;
        if (!children.has(parent)) children.set(parent, []);
        children.get(parent).push(kid);
    }
    const out = [pid];
    for (let i = 0; i < out.length; i += 1) {
        for (const kid of children.get(out[i]) || []) out.push(kid);
    }
    return out;
}

module.exports = { processState, alive, signalTree, subtree, DEAD_STATES };
