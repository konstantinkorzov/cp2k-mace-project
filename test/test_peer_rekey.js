#!/usr/bin/env node
'use strict';

/**
 * Re-pinning a rebuilt peer from the panel (TOFU rotation by the operator).
 *
 * The reported pain: when a peer recreates its node key, the master answers
 * "no master with a node key signature responds at the address" and the only
 * way out was editing results/master_trust.json by hand. The panel now gets
 * the old/new keys from the master, asks the operator and re-pins explicitly.
 *
 * These checks pin the wiring (the page and the panel proxy); the master side
 * is covered by test_peer_rekey.py.
 *
 *   node test/test_peer_rekey.js
 */

const fs = require('fs');
const path = require('path');

const ROOT = path.join(__dirname, '..');
const page = fs.readFileSync(
    path.join(ROOT, 'src', 'webserver', 'views', 'pages', 'index.ejs'), 'utf8');
const handler = fs.readFileSync(
    path.join(ROOT, 'src', 'webserver', 'reqHandler.js'), 'utf8');
const cli = fs.readFileSync(
    path.join(ROOT, 'src', 'master', 'master-cli.py'), 'utf8');

let failed = 0;

function check(name, cond, detail) {
    if (cond) {
        console.log('  PASS ' + name);
    } else {
        failed += 1;
        console.log('  FAIL ' + name + (detail ? ' - ' + detail : ''));
    }
}

console.log('--- 1. the panel proxy reaches the re-pin endpoint ---');
check('the proxy posts to /admin/trust/rekey',
    handler.includes('/admin/trust/rekey'), 'endpoint missing');
check('the proxy passes confirm through',
    handler.includes('confirm: Boolean(body.confirm)'), 'confirm missing');
check('the proxy handles the rekey action',
    handler.includes("body.action === 'rekey'"), 'rekey branch missing');
check('a peer_key_changed 409 reaches the page as structured data',
    handler.includes("code: 'peer_key_changed'")
    && handler.includes('old: body2.detail.old')
    && handler.includes('new: body2.detail.new'),
    '409 mapping missing');
check('the proxy keeps the master detail text on errors',
    handler.includes('typeof detail === \'string\''), 'detail text missing');

console.log('--- 2. the master card offers the explicit confirmation ---');
check('the add handler recognises the key change',
    page.includes("r.code === 'peer_key_changed'"), 'no key-change branch');
check('the dialog shows the old key',
    page.includes("t('was:')") && page.includes('r.old'), 'old key missing');
check('the dialog shows the new key',
    page.includes("t('now:')") && page.includes('r.new'), 'new key missing');
check('the dialog asks before changing the pin',
    page.includes("t('The node key of this master has changed. Accept the new key?')"),
    'confirmation text missing');
check('re-pin is sent only with confirm: true',
    page.includes("{ port, action: 'rekey', url, confirm: true }"),
    'confirm:true call missing');
check('the peer is added again after the re-pin',
    /rekeyed\.ok[\s\S]{0,120}action: 'add'/.test(page),
    'add after rekey missing');

console.log('--- 3. the CLI has the same path ---');
check('the CLI posts to /admin/trust/rekey',
    cli.includes('"/admin/trust/rekey"'), 'CLI endpoint missing');
check('the CLI needs --confirm to accept the new key',
    cli.includes('"--confirm"') && cli.includes('args.confirm'),
    'CLI confirm flag missing');
check('the CLI prints both keys',
    cli.includes('old:') && cli.includes('new:'), 'CLI key output missing');

console.log('--- 4. the inline page script still compiles ---');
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
