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
    console.log('--- 0. the web update is on by default, =0 disables it ---');
    delete process.env.WEBUI_ALLOW_UPDATE;
    check('the update is enabled by default', update.enabled() === true);
    process.env.WEBUI_ALLOW_UPDATE = '0';
    check('WEBUI_ALLOW_UPDATE=0 disables it', update.enabled() === false);
    let spawned = 0;
    update._inject(null, () => { spawned += 1; return { pid: 1, unref() {} }; });
    const refused = update.start();
    check('the launcher refuses while disabled', refused.pid === null
        && /disabled/.test(refused.error || ''), refused);
    check('and nothing is spawned', spawned === 0, spawned);
    delete process.env.WEBUI_ALLOW_UPDATE;

    console.log('--- 1. a stale branch is behind (legacy mode) ---');
    process.env.UPDATE_REQUIRE_SIGNED = '0';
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
    check('the answer says the run is allowed by default', st.allow_run === true, st);
    process.env.WEBUI_ALLOW_UPDATE = '0';
    await update.check(true);
    check('WEBUI_ALLOW_UPDATE=0 hides the run',
        (await update.check()).allow_run === false);
    delete process.env.WEBUI_ALLOW_UPDATE;
    check('enabled() is true without the variable', update.enabled() === true);

    console.log('--- 1b. signed tags: only a verified tag is offered ---');
    process.env.UPDATE_REQUIRE_SIGNED = '1';
    const os = require('os');
    const trust = path.join(os.tmpdir(), 'allowed_signers_test');
    fs.writeFileSync(trust, 'tester@example.com ssh-ed25519 AAAA\n');
    process.env.UPDATE_ALLOWED_SIGNERS = trust;
    update._inject(fakeGit([
        ['describe --tags --abbrev=0', { ok: true, out: 'v30.1.0', err: '' }],
        ['fetch --quiet --tags', { ok: true, out: '', err: '' }],
        ['tag --list', { ok: true, out: 'v30.1.2\nv30.1.1\nv30.1.0', err: '' }],
        ['verify-tag v30.1.2', { ok: true, out: '', err: '' }],
        ['rev-list --count HEAD..v30.1.2', { ok: true, out: '2', err: '' }],
        ['log --format', { ok: true, out: 'bbb fix it\nccc add it', err: '' }],
    ], []));
    st = await update.check(true);
    check('a signed tag is offered', st.ok === true && st.tag === 'v30.1.2', st);
    check('the distance to the tag is shown', st.behind === 2, st.behind);
    check('the current release is read from a tag', st.local === 'v30.1.0', st.local);

    update._inject(fakeGit([
        ['describe --tags --abbrev=0', { ok: true, out: 'v30.1.0', err: '' }],
        ['fetch --quiet --tags', { ok: true, out: '', err: '' }],
        ['tag --list', { ok: true, out: 'v30.1.2\nv30.1.1\nv30.1.0', err: '' }],
        ['verify-tag', { ok: false, out: '', err: 'No principal matched.' }],
    ], []));
    st = await update.check(true);
    check('a tag that does not verify is not offered',
        st.ok === false && st.behind === 0 && /signed release tag/.test(st.reason), st);

    process.env.UPDATE_ALLOWED_SIGNERS = '/nonexistent/allowed_signers';
    process.env.WEBUI_ALLOW_UPDATE = '1';
    update._inject(fakeGit([], []));
    st = await update.check(true);
    check('without the trust file signed updates fail closed',
        st.ok === false && /allowed_signers/.test(st.reason), st);
    delete process.env.WEBUI_ALLOW_UPDATE;
    process.env.UPDATE_ALLOWED_SIGNERS = trust;
    process.env.UPDATE_REQUIRE_SIGNED = '0';

    console.log('--- 2. the answer is cached, force refreshes it ---');
    update._inject(fakeGit([
        ['rev-parse --abbrev-ref HEAD', { ok: true, out: 'main', err: '' }],
        ['rev-parse --short HEAD', { ok: true, out: 'aaaa111', err: '' }],
        ['fetch', { ok: true, out: '', err: '' }],
        ['rev-parse --short origin/main', { ok: true, out: 'bbbb222', err: '' }],
        ['rev-list --count HEAD..origin/main', { ok: true, out: '3', err: '' }],
        ['log --format', { ok: true, out: 'bbbb222 fix it\ncccc333 add it', err: '' }],
    ], calls));
    calls.length = 0;                    // the injected runner pushes here
    await update.check(true);            // refill the cache
    const before = calls.length;
    await update.check();                // cached
    check('a cached answer makes no git calls', calls.length === before,
        calls.length + ' vs ' + before);
    await update.check(true);
    check('force runs git again', calls.length > before);

    console.log('--- 2b. concurrent refreshes share one git check ---');
    let releaseFetch;
    const gate = new Promise((resolve) => { releaseFetch = resolve; });
    let fetchCount = 0;
    update._inject(async (args) => {
        const key = args.join(' ');
        if (key.includes('fetch')) {
            fetchCount += 1;
            await gate;
        }
        if (key.includes('rev-parse --abbrev-ref HEAD')) return { ok: true, out: 'main', err: '' };
        if (key.includes('rev-parse --short HEAD')) return { ok: true, out: 'aaaa111', err: '' };
        if (key.includes('fetch')) return { ok: true, out: '', err: '' };
        if (key.includes('rev-parse --short origin/main')) return { ok: true, out: 'bbbb222', err: '' };
        if (key.includes('rev-list --count')) return { ok: true, out: '1', err: '' };
        if (key.includes('log --format')) return { ok: true, out: 'bbb222 one', err: '' };
        return { ok: false, out: '', err: 'unexpected git call: ' + key };
    });
    const p1 = update.check(true);
    const p2 = update.check(true);
    releaseFetch();
    const [a1, a2] = await Promise.all([p1, p2]);
    check('two forced checks at once run one git fetch',
        fetchCount === 1 && a1.behind === 1 && a2 === a1,
        [fetchCount, a1, a2]);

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
    update.start('v30.1.2');
    check('the verified tag is passed to the script',
        launched.opts.env.UPDATE_TAG === 'v30.1.2',
        launched.opts.env.UPDATE_TAG);
    check('the launcher reports the log offset',
        Number.isInteger(started.offset) && started.offset >= 0, started);

    console.log('--- 4b. update status exposes failures instead of silent reload ---');
    const logPath = update.LOG_FILE;
    const logBefore = fs.existsSync(logPath) ? fs.readFileSync(logPath) : null;
    try {
        update.start('v30.1.2');
        let st2 = update.status();
        check('while the script works the status is running',
            st2.ok && st2.state === 'running', st2);
        fs.appendFileSync(logPath,
            '=== 2099-01-01T00:00:00+00:00 update: HEAD abc\n'
            + 'target tag: v30.1.2\n'
            + 'FAIL dirty tree ( src/dftnet/worker/runner.py) - '
            + 'commit or stash local code changes; nothing was stopped\n');
        st2 = update.status();
        check('a dirty-tree failure is reported with its reason',
            st2.ok && st2.state === 'failed'
            && /dirty tree/.test(st2.error || ''), st2);
        check('the status carries the log tail',
            /dirty tree/.test(st2.tail || ''), st2.tail);
        update.start('v30.1.2');
        fs.appendFileSync(logPath,
            '=== 2099-01-01T00:00:00+00:00 update: HEAD abc\n'
            + '=== 2099-01-01T00:00:10+00:00 update done\n');
        st2 = update.status();
        check('a finished update is reported as done',
            st2.ok && st2.state === 'done', st2);
    } finally {
        if (logBefore === null) {
            try { fs.unlinkSync(logPath); } catch (e) { /* none */ }
        } else {
            fs.writeFileSync(logPath, logBefore);
        }
    }
    delete process.env.WEBUI_ALLOW_UPDATE;

    console.log('--- 5. the script: verify first, then stop, then start ---');
    const script = fs.readFileSync(SCRIPT, 'utf8');
    const mode = fs.statSync(SCRIPT).mode;
    check('the script is executable', (mode & 0o111) !== 0, mode.toString(8));
    const verifyAt = script.indexOf('verify-tag');
    const checkoutAt = script.indexOf('checkout --quiet --detach');
    const stopAt = script.indexOf('stop_group');
    check('it fetches tags', script.includes('fetch --quiet --tags'), 'fetch');
    check('it verifies the tag before it checks out',
        verifyAt > 0 && verifyAt < checkoutAt, [verifyAt, checkoutAt]);
    check('it checks out the tag, not a branch',
        checkoutAt > 0 && script.includes('--detach'), checkoutAt);
    check('verification runs before anything is stopped',
        verifyAt > 0 && verifyAt < stopAt, [verifyAt, stopAt]);
    check('it refuses a tag older than the running one',
        script.includes('older than'), 'rollback');
    check('it refuses a tag that is already behind HEAD',
        script.includes('behind HEAD'), 'rollback');
    check('a failed verification exits non-zero',
        script.includes('not signed by a pinned key'), 'signature');
    check('the trust file is named and checked',
        script.includes('UPDATE_ALLOWED_SIGNERS')
        && script.includes('allowed_signers'), 'trust');
    for (const role of ['src/master/main.py', 'src/worker/template_worker.py',
                        'mace_pipeline/run_mace.py', 'src/webserver/index.js']) {
        check('it stops ' + role, script.includes(role), role);
    }
    check('it starts the panel again', /setsid node "\$PANEL"/.test(script));

    console.log(failed ? '\nRESULT: FAIL ' + failed : '\nRESULT: PASS');
    process.exit(failed ? 1 : 0);
}

main().catch((e) => {
    console.log('FAIL the test itself: ' + e);
    process.exit(1);
});
