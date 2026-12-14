#!/usr/bin/env node
'use strict';

/**
 * "A new version on GitHub": the check and the update launcher.
 *
 * The panel is one of the processes that must die for the new code to load, so
 * the update is a detached script. Pinned here: the check reads the remote (and
 * caches it), a failure hides the button instead of breaking the panel, the
 * launcher starts `bash scripts/panel_update.sh` detached, and the script pulls
 * BEFORE it stops anything (a failed update must not take the node down).
 *
 *   node test/test_update.js
 */

const fs = require('fs');
const path = require('path');

const ROOT = path.join(__dirname, '..');
const update = require(path.join(ROOT, 'src', 'webserver', 'update.js'));
const SCRIPT = path.join(ROOT, 'scripts', 'panel_update.sh');

let failed = 0;

function check(name, cond, detail) {
    if (cond) {
        console.log('  PASS ' + name);
    } else {
        failed += 1;
        console.log('  FAIL ' + name + (detail ? ' - ' + detail : ''));
    }
}

function fakeGit(answers, calls) {
    return (args) => {
        calls.push(args.join(' '));
        for (const [needle, reply] of answers) {
            if (args.join(' ').includes(needle)) return reply;
        }
        return { ok: false, out: '', err: 'unexpected git call: ' + args.join(' ') };
    };
}

async function main() {
    console.log('--- 0. the web update is off unless asked for ---');
    delete process.env.WEBUI_ALLOW_UPDATE;
    check('the update is disabled by default', update.enabled() === false);
    let spawned = 0;
    update._inject(null, () => { spawned += 1; return { pid: 1, unref() {} }; });
    const refused = update.start();
    check('the launcher refuses while disabled', refused.pid === null
        && /disabled/.test(refused.error || ''), refused);
    check('and nothing is spawned', spawned === 0, spawned);

    console.log('--- 1. a stale branch is behind ---');
    let calls = [];
    update._inject(fakeGit([
        ['rev-parse --abbrev-ref HEAD', { ok: true, out: 'main', err: '' }],
        ['rev-parse --short HEAD', { ok: true, out: 'aaaa111', err: '' }],
        ['fetch', { ok: true, out: '', err: '' }],
        ['rev-parse --short origin/main', { ok: true, out: 'bbbb222', err: '' }],
        ['rev-list --count HEAD..origin/main', { ok: true, out: '3', err: '' }],
        ['log --format', { ok: true, out: 'bbbb222 fix it\ncccc333 add it', err: '' }],
    ], calls));
    let st = await update.check(true);
    check('the branch is read', st.branch === 'main', st);
    check('both revisions are shown', st.local === 'aaaa111' && st.remote === 'bbbb222',
        st);
    check('three commits behind', st.behind === 3, st.behind);
    check('the commit subjects are shown', st.commits.length === 2, st.commits);
    check('the answer is ok', st.ok === true);
    check('the answer says the run is not allowed', st.allow_run === false, st);
    process.env.WEBUI_ALLOW_UPDATE = '1';
    await update.check(true);
    check('the answer allows the run once enabled',
        (await update.check()).allow_run === true);
    check('enabled() follows the env', update.enabled() === true);
    delete process.env.WEBUI_ALLOW_UPDATE;

    console.log('--- 2. the answer is cached, force refreshes it ---');
    calls.length = 0;                    // the injected runner pushes here
    await update.check(true);            // refill the cache
    const before = calls.length;
    await update.check();                // cached
    check('a cached answer makes no git calls', calls.length === before,
        calls.length + ' vs ' + before);
    await update.check(true);
    check('force runs git again', calls.length > before);

    console.log('--- 3. a failure hides the button, it does not throw ---');
    update._inject(fakeGit([
        ['rev-parse --abbrev-ref HEAD', { ok: true, out: 'main', err: '' }],
        ['rev-parse --short HEAD', { ok: true, out: 'aaaa111', err: '' }],
        ['fetch', { ok: false, out: '', err: 'could not resolve host: github.com' }],
    ], []));
    st = await update.check(true);
    check('an offline panel is not behind', st.behind === 0 && st.ok === false, st);
    check('and says why', /github/.test(st.reason), st.reason);

    update._inject(fakeGit([
        ['rev-parse --abbrev-ref HEAD', { ok: true, out: 'HEAD', err: '' }],
    ], []));
    st = await update.check(true);
    check('a detached checkout has no upstream', st.ok === false
        && /git branch/.test(st.reason), st);

    console.log('--- 4. the launcher is detached (once enabled) ---');
    process.env.WEBUI_ALLOW_UPDATE = '1';
    let launched = null;
    update._inject(null, (cmd, args, opts) => {
        launched = { cmd, args, opts };
        return { pid: 4242, unref() { launched.unref = true; } };
    });
    const started = update.start();
    check('it runs bash with the script', launched
        && launched.cmd === 'bash' && launched.args[0] === update.SCRIPT, launched);
    check('in its own session, in the repo', launched
        && launched.opts.detached === true && launched.opts.cwd === path.join(ROOT),
        launched && launched.opts);
    check('the panel keeps its environment', launched
        && launched.opts.env && launched.opts.env.PATH, launched && launched.opts.env);
    check('the child is unref\'d (the panel may die)', launched && launched.unref);
    check('the pid is returned', started.pid === 4242, started);
    delete process.env.WEBUI_ALLOW_UPDATE;

    console.log('--- 5. the script: pull first, then stop, then start ---');
    const script = fs.readFileSync(SCRIPT, 'utf8');
    const mode = fs.statSync(SCRIPT).mode;
    check('the script is executable', (mode & 0o111) !== 0, mode.toString(8));
    const pullAt = script.indexOf('pull --ff-only');
    const stopAt = script.indexOf('stop_group');
    check('it pulls before it stops anything', pullAt > 0 && pullAt < stopAt,
        [pullAt, stopAt]);
    for (const role of ['src/master/main.py', 'src/worker/worker.py',
                        'mace_pipeline/run_mace.py', 'src/webserver/index.js']) {
        check('it stops ' + role, script.includes(role), role);
    }
    check('it starts the panel again', /setsid node "\$PANEL"/.test(script));
    check('a failed pull exits non-zero', /exit 1/.test(script));

    console.log(failed ? '\nRESULT: FAIL ' + failed : '\nRESULT: PASS');
    process.exit(failed ? 1 : 0);
}

main().catch((e) => {
    console.log('FAIL the test itself: ' + e);
    process.exit(1);
});
