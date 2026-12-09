#!/usr/bin/env node
'use strict';

/**
 * The panel page must BOOT: its inline script has to run to the end with the DOM
 * the template actually renders, including the parts the script builds itself.
 *
 * Why this test exists: a listener attached to `#wal-content` - an element the
 * wallet tab creates only when it is built - threw at load time and killed every
 * function defined after it, so the Wallet tab came up empty and nothing pointed
 * at the cause. Here the page is rendered for real, the ids of the markup are
 * collected, and the inline script runs against a small DOM stub: an element
 * that is neither in the markup nor assigned through `innerHTML` by the script
 * is `null` (as in a browser), so an unguarded access fails with the function.
 *
 * The last check feeds the test the OLD form of that listener and expects a
 * failure: a test that cannot see the bug it was written for is worthless.
 *
 *   node test/test_panel_boot.js
 */

const fs = require('fs');
const path = require('path');

const ROOT = path.join(__dirname, '..');
const ejs = require('ejs');

let failed = 0;

function check(name, cond, detail) {
    if (cond) {
        console.log('  PASS ' + name);
    } else {
        failed += 1;
        console.log('  FAIL ' + name + (detail ? ' - ' + detail : ''));
    }
}

function idList(html) {
    const out = [];
    for (const m of html.matchAll(/\sid="([^"]+)"/g)) out.push(m[1]);
    return out;
}

function element(ids) {
    const node = {
        addEventListener() {},
        removeEventListener() {},
        classList: { add() {}, remove() {}, toggle() {}, contains: () => false },
        dataset: {},
        style: {},
        value: '',
        checked: true,
        hidden: false,
        disabled: false,
        textContent: '',
        querySelector: () => element(ids),
        querySelectorAll: () => [],
        focus() {},
        select() {},
        setSelectionRange() {},
        appendChild() {},
        removeChild() {},
        remove() {},
        closest: () => null,
        scrollIntoView() {},
        click() {},
    };
    let html = '';
    Object.defineProperty(node, 'innerHTML', {
        get: () => html,
        // A built tab registers its own ids, exactly like the browser does.
        set: (value) => {
            html = String(value == null ? '' : value);
            for (const id of idList(html)) ids.add(id);
        },
    });
    return node;
}

function boot(html) {
    const markup = html.replace(/<script[\s\S]*?<\/script>/g, '');
    const ids = new Set(idList(markup));
    const errors = [];

    const scripts = [...html.matchAll(/<script(?![^>]*\bsrc=)[^>]*>([\s\S]*?)<\/script>/g)]
        .map((m) => m[1]);
    if (!scripts.length) return { ok: false, ids, errors: ['no inline script'] };

    const document = {
        getElementById: (id) => (ids.has(String(id)) ? element(ids) : null),
        querySelector: (sel) => {
            const s = String(sel || '');
            if (s.startsWith('#')) return document.getElementById(s.slice(1));
            return null;               // a non-id selector: nothing to bind to
        },
        querySelectorAll: () => [],
        createElement: () => element(ids),
        addEventListener() {},
        body: element(ids),
    };
    const location = { href: '', reload() {} };
    const window = { isSecureContext: false, location, addEventListener() {} };
    const localStorage = { getItem: () => null, setItem() {}, removeItem() {} };
    const fetchStub = () => Promise.reject(new Error('offline: the test does not call the API'));
    const noop = () => 0;

    const Money = require(path.join(ROOT, 'src', 'webserver', 'static_pages', 'money.js'));
    const VerifyBar = require(path.join(ROOT, 'src', 'webserver', 'static_pages',
        'verifybar.js'));
    const run = (code) => new Function(
        'document', 'window', 'localStorage', 'fetch', 'setTimeout', 'setInterval',
        'location', 'navigator', 'Money', 'VerifyBar', 'alert', 'confirm', 'prompt',
        code)(document, window, localStorage, fetchStub, noop, noop,
              location, { clipboard: null }, Money, VerifyBar,
              () => {}, () => false, () => null);

    scripts.forEach((code) => {
        const js = code.replace(/<%[-=][\s\S]*?%>/g, 'null');
        try {
            run(js);
        } catch (e) {
            errors.push(String((e && e.stack) || e).split('\n').slice(0, 4).join(' | '));
        }
    });
    return { ok: errors.length === 0, ids, errors };
}

function main() {
    const file = path.join(ROOT, 'src', 'webserver', 'views', 'pages', 'index.ejs');
    console.log('--- the page boots with the DOM the template renders');
    ejs.renderFile(file, { lang: 'en', T: (s) => s, i18n: {} }, {}, (err, html) => {
        if (err) {
            check('the template renders', false, err.message);
            process.exit(1);
        }
        check('the template renders', true);
        const good = boot(html);
        check('the inline script runs to the end', good.ok, good.errors[0]);
        const markup = html.replace(/<script[\s\S]*?<\/script>/g, '');
        const markupIds = new Set(idList(markup));
        for (const id of ['cp2k-refresh', 'btn-forks', 'btn-update', 'update-modal',
                          'master-list', 'worker-list', 'w-master-checks']) {
            check('the markup has #' + id, markupIds.has(id), id);
        }
        check('the wallet tab is not in the markup',
            !markupIds.has('wal-content'), 'wal-content found in the markup');
        check('the wallet tab was built by the script',
            good.ids.has('wal-content') && good.ids.has('wal-open')
            && good.ids.has('wal-send'),
            [...good.ids].filter((i) => i.startsWith('wal-')).join(','));

        // Sensitivity: the OLD listener form - attached to the built tab at load
        // time - must be caught, or this test cannot see the bug it exists for.
        const broken = html.replace(
            "document.addEventListener('click', async (ev) => {",
            "$('#wal-content').addEventListener('click', async (ev) => {");
        check('the replacement really changed the page', broken !== html);
        const bad = boot(broken);
        check('the old wallet listener is caught', !bad.ok,
            'the boot with the old listener reported no error');

        console.log(failed ? '\nRESULT: FAIL ' + failed : '\nRESULT: PASS');
        process.exit(failed ? 1 : 0);
    });
}

main();
