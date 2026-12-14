'use strict';

/**
 * "A new version on GitHub": check the git remote, and on request run a
 * detached script that pulls the code, stops every role and restarts the panel.
 *
 * The check is a network call (git fetch), so its result is cached and a failure
 * only hides the button - a panel in an offline network works as before. The
 * update itself never runs inside the panel: the panel is one of the processes
 * that must die for the new code to be loaded, so it hands the work to
 * `scripts/panel_update.sh` and lets it go.
 *
 * `_git` / `_spawn` exist for the tests: the panel never replaces them.
 */

const { execFile, spawn } = require('child_process');
const fs = require('fs');
const path = require('path');

const ROOT = path.join(__dirname, '..', '..');
const SCRIPT = path.join(ROOT, 'scripts', 'panel_update.sh');
const LOG_FILE = path.join(ROOT, 'logs', 'update.log');
const CACHE_MS = 10 * 60 * 1000;

let cache = { at: 0, value: null };

/**
 * Is the web update button allowed on this node?
 *
 * ON by default: the update only applies a release tag signed by the operator's
 * key (verified against allowed_signers), so the panel session alone cannot
 * push arbitrary code (audit 2026-12-14, H-2). WEBUI_ALLOW_UPDATE=0 disables
 * the button for a hand-maintained node.
 */
function enabled() {
    return process.env.WEBUI_ALLOW_UPDATE !== '0';
}

/** Are updates limited to tags signed by the pinned key? (default: yes) */
function signedOnly() {
    return (process.env.UPDATE_REQUIRE_SIGNED || '1') === '1';
}

/** The trust anchor: the operator's allowed_signers, mounted read-only. */
function trustFile() {
    return process.env.UPDATE_ALLOWED_SIGNERS || '/etc/cp2k/allowed_signers';
}

/**
 * `git` argv, run as the repository owner when the panel is root.
 *
 * The panel runs as root in the container while the checkout belongs to the
 * operator: a `git fetch` by root leaves `.git/FETCH_HEAD` root-owned and the
 * operator's own git then fails with "permission denied". `setpriv` runs the
 * same command as the owner; without it the plain call is used.
 */
function gitArgv(args) {
    const base = ['-C', ROOT, '-c', `safe.directory=${ROOT}`, ...args];
    if (typeof process.getuid === 'function' && process.getuid() === 0
            && fs.existsSync('/usr/bin/setpriv')) {
        try {
            const st = fs.statSync(ROOT);
            if (st.uid !== 0) {
                return {
                    cmd: '/usr/bin/setpriv',
                    args: [`--reuid=${st.uid}`, `--regid=${st.gid}`,
                           '--clear-groups', 'git', ...base],
                };
            }
        } catch (e) { /* fall back to plain git */ }
    }
    return { cmd: 'git', args: base };
}

function defaultGit(args, timeoutMs) {
    const argv = gitArgv(args);
    return new Promise((resolve) => {
        execFile(argv.cmd, argv.args,
            { timeout: timeoutMs, maxBuffer: 2 * 1024 * 1024 },
            (err, stdout, stderr) => resolve({
                ok: !err,
                out: String(stdout || '').trim(),
                err: String(stderr || (err && err.message) || '').trim(),
            }));
    });
}

/**
 * Read-only git as root: `git verify-tag` starts ssh-keygen, and running it
 * under setpriv fails when the image has no passwd entry for the checkout's
 * uid ("No user exists for uid 1000"). Verification writes nothing.
 */
function defaultReadGit(args, timeoutMs) {
    return new Promise((resolve) => {
        execFile('git', ['-C', ROOT, '-c', `safe.directory=${ROOT}`, ...args],
            { timeout: timeoutMs, maxBuffer: 2 * 1024 * 1024 },
            (err, stdout, stderr) => resolve({
                ok: !err,
                out: String(stdout || '').trim(),
                err: String(stderr || (err && err.message) || '').trim(),
            }));
    });
}

let git = defaultGit;
let readGit = defaultReadGit;
let spawner = (cmd, args, opts) => spawn(cmd, args, opts);

function remember(value) {
    cache = { at: Date.now(), value };
    // One line per real check (the cache keeps it to one per 10 min): the panel
    // log then answers "why is there no button?" without a browser.
    console.log('[update] local ' + (value.local || '?')
        + ' remote ' + (value.remote || '?')
        + ' behind ' + value.behind
        + (value.reason ? ' (' + value.reason + ')' : ''));
    return value;
}

/**
 * Signed releases: offer the newest tag that verifies against the pinned key.
 *
 * The tag is the unit of update: a branch can be force-pushed, a signed tag
 * cannot be moved without the operator's private key. The check only
 * ADVERTISES the tag; the update script verifies it again and refuses a tag
 * older than the running one (a rollback is an attack too). Without the trust
 * file nothing is offered - fail closed, not open.
 */
async function checkSigned(value) {
    const trust = trustFile();
    if (enabled() && !fs.existsSync(trust)) {
        value.reason = 'signed updates need ' + trust +
            ' (allowed_signers, see PUBLISHING.md)';
        return value;
    }
    value.branch = 'tag';
    const loc = await readGit(['describe', '--tags', '--abbrev=0'], 5000);
    value.local = loc.ok ? loc.out : null;
    const fetched = await git(['fetch', '--quiet', '--tags', '--prune', 'origin'],
                              30000);
    if (!fetched.ok) {
        value.reason = fetched.err || 'git fetch --tags failed';
        return value;
    }
    const listed = await readGit(['tag', '--list', 'v*', '--sort=-v:refname'],
                                  5000);
    const tags = (listed.ok && listed.out ? listed.out.split('\n') : [])
        .slice(0, 5);
    let tag = null;
    for (const candidate of tags) {
        if (!candidate) continue;
        const verified = await readGit(
            ['-c', 'gpg.ssh.allowedSignersFile=' + trust, 'verify-tag', candidate],
            10000);
        if (verified.ok) {
            tag = candidate;
            break;
        }
    }
    if (!tag) {
        value.reason = 'no signed release tag (v*) found';
        return value;
    }
    value.tag = tag;
    value.remote = tag;
    const count = await readGit(['rev-list', '--count', 'HEAD..' + tag], 5000);
    value.behind = count.ok ? (parseInt(count.out, 10) || 0) : 0;
    if (value.behind > 0) {
        const log = await readGit(['log', '--format=%h %s', '-n', '8', 'HEAD..' + tag],
                                  5000);
        value.commits = log.ok && log.out ? log.out.split('\n') : [];
    }
    value.ok = true;
    return value;
}

/** Does the branch have a newer commit on the remote? (cached, may be slow) */
async function check(force = false) {
    if (!force && cache.value && Date.now() - cache.at < CACHE_MS) {
        return cache.value;
    }
    const value = { ok: false, behind: 0, branch: null, local: null,
                    remote: null, commits: [], reason: '', tag: null,
                    allow_run: enabled() };
    if (signedOnly()) {
        return remember(await checkSigned(value));
    }
    const br = await git(['rev-parse', '--abbrev-ref', 'HEAD'], 5000);
    if (!br.ok || !br.out || br.out === 'HEAD') {
        value.reason = 'the panel does not run from a git branch';
        return remember(value);
    }
    value.branch = br.out;
    const loc = await git(['rev-parse', '--short', 'HEAD'], 5000);
    value.local = loc.ok ? loc.out : null;
    const fetched = await git(['fetch', '--quiet', 'origin', value.branch], 30000);
    if (!fetched.ok) {
        value.reason = fetched.err || 'git fetch failed';
        return remember(value);
    }
    const ref = `origin/${value.branch}`;
    const rem = await git(['rev-parse', '--short', ref], 5000);
    value.remote = rem.ok ? rem.out : null;
    const count = await git(['rev-list', '--count', `HEAD..${ref}`], 5000);
    value.behind = count.ok ? (parseInt(count.out, 10) || 0) : 0;
    if (value.behind > 0) {
        const log = await git(['log', '--format=%h %s', '-n', '8', `HEAD..${ref}`],
                              5000);
        value.commits = log.ok && log.out ? log.out.split('\n') : [];
    }
    value.ok = true;
    return remember(value);
}

/** Start the detached update script: verify the tag, stop the roles and the panel, restart. */
function start(tag) {
    if (!enabled()) {
        return { pid: null,
                 error: 'the web update is disabled (WEBUI_ALLOW_UPDATE=0): ' +
                        'update by hand or drop the variable' };
    }
    fs.mkdirSync(path.dirname(LOG_FILE), { recursive: true });
    const fd = fs.openSync(LOG_FILE, 'a');
    // The restarted panel keeps the same settings; the script gets the exact
    // tag that was verified, never "whatever is newest at run time".
    const env = Object.assign({}, process.env);
    if (tag) env.UPDATE_TAG = String(tag);
    const child = spawner('bash', [SCRIPT], {
        cwd: ROOT,
        env,
        detached: true,
        stdio: ['ignore', fd, fd],
    });
    child.unref();
    try { fs.closeSync(fd); } catch (e) { /* the child keeps its own copy */ }
    return { pid: child.pid || null };
}

/** Tests only: replace the git runner and the spawner. */
function _inject(runner, launched) {
    if (runner) {
        git = runner;
        readGit = runner;
    }
    if (launched) spawner = launched;
}

module.exports = { check, start, enabled, _inject, SCRIPT, LOG_FILE };
