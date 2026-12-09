#!/usr/bin/env node
'use strict';

/**
 * The panel draws numbers, names and URLs that come from other nodes
 * (heights, peers, fork tips). Every one of them must go through esc() before
 * it lands in HTML: a hostile master can choose its own name, peer list or
 * branch metadata. This test pins the escaped forms, so a later UI edit that
 * drops esc() fails here instead of in a browser (audit 2026-12-07, top-5 #5).
 *
 *   node test/test_panel_escape.js
 */

const fs = require('fs');
const path = require('path');

const ROOT_DIR = path.join(__dirname, '..');
const FILE = '/workspace/src/webserver/views/pages/index.ejs';
const src = fs.readFileSync(FILE, 'utf8');

let failed = 0;

function check(name, cond, detail) {
    if (cond) {
        console.log('  PASS ' + name);
    } else {
        failed += 1;
        console.log('  FAIL ' + name + (detail ? ' - ' + detail : ''));
    }
}

// The escaping helper must exist and be the single HTML escaper.
check('esc() is defined', /function esc\(/.test(src));

const required = [
    ['worker master list shows an escaped address', '${esc(shortUrl(n.url))}'],
    ['process name is escaped', '${esc(p.name)}'],
    ['external master address is escaped', '${esc(shortUrl(e.url))}'],
    ['master peer chip is escaped', '${esc(shortUrl(u))}'],
    ['fork peer is escaped', "${esc(b.peer || '')}"],
    ['network source is escaped', '${esc(n.remembered'],
    ['start dialog lists existing wallets', 'id="wm-name-select"'],
    ['the dialog fills the wallet dropdown', 'nameSelect.innerHTML = wallets.map'],
    ['the dialog preselects a wallet', 'wallets[0].name'],
    ['the dialog hides the fields when no wallet exists', 'showFields(false)'],
    ['the empty dialog names the directory', 'no wallets found in the directory {dir}'],
    // The paperclip: a pinned master is asked first, and the pin reaches the worker.
    ['a master can be pinned as the priority', 'data-pin="${esc(n.url)}"'],
    ['the pinned state is drawn', "prio === n.url ? 'on' : ''"],
    ['the default pin is the local master', 'function isLocalMaster(url)'],
    ['the pin resolves to a master', 'function priorityMaster()'],
    ['the pin is sent with the worker start', 'priority: priorityMaster(),'],
    ['the worker card names its priority', 'esc(shortUrl(p.priority))'],
    // Where the reward goes: both role cards and the master status.
    ['the worker card shows the reward address', 'esc(p.rewardAddress)'],
    ['the master card shows the reward address', 'esc(info.reward)'],
    // Copying: the address text and the icon both carry the target, the
    // listener sits on the list because it is rebuilt on every refresh.
    ['a wallet address can be copied', 'data-copy="${esc(a.address)}"'],
    ['the copy listener survives a rebuild', "$('#wal-content').addEventListener"],
    ['the toast exists', 'function toast(text)'],
    ['the clipboard has a plain-http fallback', 'document.execCommand('],
    // The update button: hidden until the check says the branch is behind, and
    // the run is a confirmed POST (a stray one must not stop the node).
    ['the update button is in the header', 'id="btn-update"'],
    // `display: inline-flex` is an author rule and would beat the browser's
    // [hidden] rule: the button must be forced off while there is no update.
    ['the hidden button is really hidden', '.btn-update[hidden]'],
    ['the update dialog exists', 'id="update-modal"'],
    ['the warning names the roles', 'all masters and workers will be stopped'],
    ['the run requires an explicit confirm', "api('/api/update/run', { confirm: true })"],
];
for (const [label, needle] of required) {
    check(label, src.includes(needle), needle);
}

// The master's DELETE /admin/peers takes the peer as a QUERY parameter
// (FastAPI `url: str`): the panel used to send a JSON body and got a 422
// "query.url Field required" on every cross click. The proxy is in
// reqHandler.js, not in the template.
const reqHandler = fs.readFileSync(
    path.join(ROOT_DIR, 'src', 'webserver', 'reqHandler.js'), 'utf8');
check('a peer is removed with a query url',
    reqHandler.includes('?url=${encodeURIComponent(peer)}'),
    'DELETE with a body is a 422');

// Inline scripts must stay syntactically valid after EJS substitution: a
// broken quote in a dialog edit would otherwise surface only in a browser.
const scripts = [...src.matchAll(/<script>([\s\S]*?)<\/script>/g)]
    .map((m) => m[1]);
check('the page has inline scripts', scripts.length > 0);
scripts.forEach((body, i) => {
    const js = body.replace(/<%[-=][\s\S]*?%>/g, 'null');
    let err = null;
    try {
        new Function(js); // compile only, never run
    } catch (e) {
        err = String(e);
    }
    check('inline script ' + i + ' compiles', !err, err || '');
});

// Raw interpolations of foreign values in HTML context are the bug this test
// exists for.
const forbidden = [
    ['a raw network url', '${n.url}'],
    ['a raw process name', '${p.name}'],
    ['a raw external url', '${e.url}'],
    ['a raw fork peer', '${b.peer}'],
    ['a raw peer chip', '<span class="chip">${u}</span>'],
];
for (const [label, needle] of forbidden) {
    check('no ' + label, !src.includes(needle), needle);
}

// The overview timer rebuilds the master cards; a peer draft and the caret
// must survive that rebuild or the operator cannot type an address.
check('peer input draft is captured before the rebuild',
      src.includes("drafts[inp.dataset.peerInput] = inp.value"));
check('peer input draft is restored after the rebuild',
      src.includes("if (drafts[port]) inp.value = drafts[port]"));
check('peer input focus and caret are restored',
      src.includes("focused = { port: inp.dataset.peerInput") &&
      src.includes("inp.setSelectionRange(focused.start, focused.end)"));

// The worker gets every known master; the list has no per-run checkboxes.
check('the worker start sends every known master',
      src.includes("const masters = network.map((n) => n.url)"));
check('the known-master list has no selection checkboxes',
      !src.includes('<input type="checkbox" value="${esc(n.url)}"'));
check('the worker tab has no process-name field',
      !src.includes('id="w-name"'));

console.log(failed ? 'FAILED (' + failed + ')' : 'OK');
process.exit(failed ? 1 : 0);
