#!/usr/bin/env node
'use strict';

/**
 * Worker trust re-pin + the wallet recovery-phrase dialog (panel wiring).
 *
 * 1. Worker tab: the TOFU book (results/worker_trust.json) is listed, and a
 *    changed master key can be confirmed from the card; the panel proxy asks
 *    worker-cli.py (the worker has no port), and a running worker reloads the
 *    file without a restart.
 * 2. Wallet tab: pressing "Recovery phrase" opens a modal message box with the
 *    phrase and a copy-to-clipboard icon (the old inline card is gone).
 *
 * The master side and the CLI logic are covered by test_peer_rekey.py and
 * test_worker_rekey.py.
 *
 *   node test/test_worker_rekey.js
 */

const fs = require('fs');
const path = require('path');

const ROOT = path.join(__dirname, '..');
const page = fs.readFileSync(
    path.join(ROOT, 'src', 'webserver', 'views', 'pages', 'index.ejs'), 'utf8');
const handler = fs.readFileSync(
    path.join(ROOT, 'src', 'webserver', 'reqHandler.js'), 'utf8');
const cli = fs.readFileSync(
    path.join(ROOT, 'src', 'worker', 'worker-cli.py'), 'utf8');

let failed = 0;

function check(name, cond, detail) {
    if (cond) {
        console.log('  PASS ' + name);
    } else {
        failed += 1;
        console.log('  FAIL ' + name + (detail ? ' - ' + detail : ''));
    }
}

console.log('--- 1. worker trust API in the panel proxy ---');
check('the proxy lists worker trust',
    handler.includes("app.get('/api/worker/trust', onWorkerTrust)"),
    'list route missing');
check('the proxy re-pins worker trust',
    handler.includes("app.post('/api/worker/trust/rekey', onWorkerTrustRekey)"),
    'rekey route missing');
check('list runs worker-cli trust list',
    handler.includes("'src/worker/worker-cli.py', 'trust', 'list'"),
    'cli list call missing');
check('rekey passes the url and confirm',
    handler.includes("'src/worker/worker-cli.py', 'trust', 'rekey'")
    && handler.includes("args.push('--confirm')"),
    'cli rekey call missing');

console.log('--- 2. worker trust is shown in the master tab only ---');
check('the worker tab has no separate trust list or refresh button',
    !page.includes('id="w-trust-list"')
    && !page.includes('id="w-trust-refresh"'),
    'worker-tab trust controls still present');
check('the master tab lists the pinned master keys (worker trust)',
    page.includes('id="trust-worker-list"')
    && page.includes('T("Pinned master keys (worker trust)")'),
    'trust-worker-list missing');
check('the page reads the worker trust',
    page.includes("api('/api/worker/trust')"), 'list call missing');
check('the page re-pins worker trust only with confirm: true',
    page.includes("api('/api/worker/trust/rekey', { url: target.url, confirm: true })")
    && !page.includes("confirm: false })"),
    'worker rekey call missing');
check('the bulk Refresh keys warns before trusting new keys',
    /onRefreshKeys[\s\S]{0,1400}confirm\(warning/.test(page)
    && page.includes('If an address is not the node it was'),
    'warning missing');
check('the worker trust list refreshes when the master tab is opened',
    /if \(activeTab === 'master'\)[^\n]*refreshWorkerTrust\(\);/.test(page),
    'tab activation missing');
check('the master tab escapes keys and urls',
    page.includes('${esc(shortUrl(p.url))}')
    && page.includes('title="${esc(p.key)}"'),
    'escaping missing');
check('there is no per-IP worker Re-pin button',
    !page.includes('data-worker-rekey='), 'button still present');

console.log('--- 3. worker-cli.py ---');
check('the CLI has trust list',
    cli.includes('if args.action == "list"') && cli.includes('store.entries()'),
    'list action missing');
check('the CLI has trust rekey',
    cli.includes('peer_trust.rekey(args.url, trust=store')
    && cli.includes('--confirm'), 'rekey action missing');
check('the CLI prints the worker results path',
    cli.includes('worker_trust.json'), 'trust path missing');

console.log('--- 4. wallet recovery phrase is a modal message box ---');
check('the recovery modal markup exists',
    page.includes('id="recovery-modal"'), 'modal missing');
check('the phrase box lives inside the modal',
    /id="recovery-modal"[\s\S]{0,600}id="wal-recovery"/.test(page),
    'phrase box not in modal');
check('the copy icon button exists',
    /id="recovery-modal"[\s\S]{0,900}id="recovery-copy"[\s\S]{0,300}&#10697;/.test(page),
    'copy button missing');
check('the old inline recovery card is gone',
    !page.includes('wal-recovery-card'), 'old card still present');
check('the phrase box id is not duplicated',
    (page.match(/id="wal-recovery"/g) || []).length === 1,
    'duplicate #wal-recovery');
check('pressing the button opens the modal',
    /async function showRecoveryPhrase\(\)[\s\S]{0,500}modal\.hidden = false/.test(page),
    'modal not opened');
check('the phrase is put into the box as text',
    /recoveryPhraseText = String\(data\.phrase \|\| ''\);[\s\S]{0,100}box\.textContent = recoveryPhraseText/.test(page),
    'phrase assignment missing');
check('the copy button copies the phrase and toasts',
    /recovery-copy[\s\S]{0,220}copyText\(recoveryPhraseText\)[\s\S]{0,120}phrase copied/.test(page),
    'copy handler missing');
check('closing clears the phrase from the DOM',
    /function closeRecovery\(\)[\s\S]{0,260}box\.textContent = ''/.test(page),
    'close cleanup missing');
check('Escape closes the recovery modal',
    page.includes("ev.key === 'Escape'") && page.includes('closeRecovery()'),
    'escape close missing');
check('a non-JSON panel answer gives a readable error, not SyntaxError',
    page.includes('without JSON - if the code was updated, restart the panel')
    && page.includes('// A stale panel process after a code update')
    && page.includes("if (r.status === 401) location.href = '/login';"),
    'api error handling missing');

console.log('--- 5. the inline page script still compiles ---');
const scripts = [...page.matchAll(/<script>([\s\S]*?)<\/script>/g)]
    .map((m) => m[1]);
let compiled = true;
let why = '';
for (const body of scripts) {
    const js = body.replace(/<%[-=][\s\S]*?%>/g, 'null');
    try {
        new Function(js); // compile only
    } catch (e) {
        compiled = false;
        why = String(e);
        break;
    }
}
check('inline scripts compile', compiled, why);

console.log('');
console.log(`RESULT: ${failed ? 'FAIL' : 'PASS'} (${failed} failed)`);
process.exit(failed ? 1 : 0);
