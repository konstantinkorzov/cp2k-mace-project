#!/usr/bin/env node
'use strict';

/**
 * Trusted client keys (secure_clients): pure validation helpers and the panel
 * endpoints with a stopped master (overlay edit in results/config.local.json).
 *
 *   node test/test_secure_clients.js
 */

const fs = require('fs');
const path = require('path');

const ROOT = path.join(__dirname, '..');
const sc = require('../src/webserver/secure_clients.js');
const cfgOverlay = require('../src/webserver/config_overlay.js');
const procs = require('../src/webserver/procs.js');
const reqHandler = require('../src/webserver/reqHandler.js');

let failures = 0;

function check(name, cond, detail) {
    if (cond) {
        console.log('  PASS ' + name);
    } else {
        failures += 1;
        console.log('  FAIL ' + name + (detail ? ' - ' + detail : ''));
    }
}

const TMP_DIR = path.join(ROOT, 'logs', 'secure_clients_unit_' + process.pid);
const OVERLAY = path.join(TMP_DIR, 'config.local.json');
const KEY = 'ab'.repeat(32);
const KEY2 = 'cd'.repeat(32);

function cleanup() {
    try { fs.rmSync(TMP_DIR, { recursive: true, force: true }); } catch (e) { /* none */ }
}

async function main() {
    console.log('--- validation helpers ---');
    check('normalizeList lower-cases, trims and de-duplicates',
        JSON.stringify(sc.normalizeList(['  ' + KEY.toUpperCase() + ' ', KEY, 'junk', 7]))
        === JSON.stringify([KEY]));
    check('normalizeList accepts comma/space text',
        JSON.stringify(sc.normalizeList(KEY + ', ' + KEY2 + '\n junk '))
        === JSON.stringify([KEY, KEY2]));
    check('validKey accepts 64 hex after trim/lower-case',
        sc.validKey('  ' + KEY.toUpperCase() + ' ') === KEY);
    for (const bad of ['', 'xyz', 'a'.repeat(63), 'a'.repeat(65), 'g'.repeat(64), null]) {
        check('validKey rejects ' + JSON.stringify(bad && String(bad).slice(0, 8)),
            sc.validKey(bad) === '');
    }
    const added = sc.addToList([KEY], KEY2);
    check('addToList appends a new key',
        added.ok === true && added.keys.join(',') === [KEY, KEY2].join(','));
    const dup = sc.addToList([KEY], ' ' + KEY.toUpperCase() + ' ');
    check('addToList rejects a duplicate with 409',
        dup.ok === false && dup.code === 409, JSON.stringify(dup));
    const junk = sc.addToList([KEY], 'not-a-key');
    check('addToList rejects a bad key with 400',
        junk.ok === false && junk.code === 400, JSON.stringify(junk));
    const rm = sc.removeFromList([KEY, KEY2], KEY);
    check('removeFromList removes the key',
        rm.ok === true && rm.keys.join(',') === KEY2);
    const gone = sc.removeFromList([KEY], KEY2);
    check('removeFromList of an absent key is 404',
        gone.ok === false && gone.code === 404, JSON.stringify(gone));
    check('detailText reads a FastAPI detail string',
        sc.detailText(JSON.stringify({ detail: 'nope' }), 'fb') === 'nope');
    check('detailText falls back for non-JSON',
        sc.detailText('<html>', 'fb') === 'fb');

    console.log('--- panel endpoints with a stopped master (overlay) ---');
    fs.mkdirSync(TMP_DIR, { recursive: true });
    const app = {
        locals: { paths: {
            CONFIG_PATH: path.join(ROOT, 'src', 'config.json'),
            CONFIG_OVERLAY_PATH: OVERLAY,
            RESULTS_DIR: TMP_DIR,
        } },
        routes: {},
        get(p, h) { this.routes['GET ' + p] = h; },
        post(p, h) { this.routes['POST ' + p] = h; },
        delete(p, h) { this.routes['DELETE ' + p] = h; },
        use() {},
    };
    reqHandler.handle(app);
    check('the secure-clients routes are registered',
        Boolean(app.routes['GET /api/master/secure-clients'])
        && Boolean(app.routes['POST /api/master/secure-clients'])
        && Boolean(app.routes['POST /api/master/secure-clients/remove']));
    const savedMasterRunning = procs.masterRunning;
    procs.masterRunning = () => null;
    try {
        function call(handler, req) {
            return new Promise((resolve) => {
                const res = {
                    statusCode: 200,
                    status(c) { this.statusCode = c; return this; },
                    json(body) { resolve({ status: this.statusCode, body }); },
                };
                Promise.resolve(handler(req, res))
                    .catch((e) => resolve({ status: 500, body: { error: String(e) } }));
            });
        }
        const get = app.routes['GET /api/master/secure-clients'];
        const add = app.routes['POST /api/master/secure-clients'];
        const del = app.routes['POST /api/master/secure-clients/remove'];

        let r = await call(get, { query: { port: 9 } });
        check('an empty overlay lists no keys and is not live',
            r.status === 200 && r.body.ok === true && r.body.live === false
            && r.body.keys.length === 0, JSON.stringify(r.body));

        r = await call(add, { body: { key: '  ' + KEY.toUpperCase() + '  ', port: 9 } });
        check('a valid key is saved to the overlay',
            r.status === 200 && r.body.ok === true && r.body.live === false
            && r.body.keys[0] === KEY, JSON.stringify(r.body));
        const overlay = JSON.parse(fs.readFileSync(OVERLAY, 'utf8'));
        check('results/config.local.json holds the normalised key',
            JSON.stringify(overlay.secure_clients) === JSON.stringify([KEY]),
            JSON.stringify(overlay));

        r = await call(add, { body: { key: KEY, port: 9 } });
        check('a duplicate is a visible 409 error',
            r.status === 409 && r.body.ok === false
            && /already/.test(String(r.body.error)), JSON.stringify(r.body));
        r = await call(add, { body: { key: 'xyz', port: 9 } });
        check('an invalid key is a visible 400 error and the file is unchanged',
            r.status === 400 && r.body.ok === false
            && JSON.stringify(JSON.parse(fs.readFileSync(OVERLAY, 'utf8')).secure_clients)
                === JSON.stringify([KEY]), JSON.stringify(r.body));

        r = await call(get, { query: { port: 9 } });
        check('the list shows the saved key from the overlay',
            r.body.keys.length === 1 && r.body.keys[0] === KEY, JSON.stringify(r.body));

        r = await call(add, { body: { key: KEY2, port: 9 } });
        check('a second key is appended',
            r.body.keys.length === 2 && r.body.keys[1] === KEY2, JSON.stringify(r.body));

        r = await call(del, { body: { key: KEY2, port: 9 } });
        check('removing a key updates the overlay',
            r.status === 200 && r.body.ok === true
            && JSON.stringify(r.body.keys) === JSON.stringify([KEY])
            && JSON.stringify(JSON.parse(fs.readFileSync(OVERLAY, 'utf8')).secure_clients)
                === JSON.stringify([KEY]), JSON.stringify(r.body));
        r = await call(del, { body: { key: KEY2, port: 9 } });
        check('removing an absent key is a 404 error',
            r.status === 404 && r.body.ok === false, JSON.stringify(r.body));
        r = await call(del, { body: { key: KEY, port: 9 } });
        const overlay2 = JSON.parse(fs.readFileSync(OVERLAY, 'utf8'));
        check('removing the last key drops the overlay entry',
            r.body.ok === true && r.body.keys.length === 0
            && !('secure_clients' in overlay2), JSON.stringify(overlay2));

        // The merged config (what the next master start loads) sees the
        // overlay exactly like the form does.
        await call(add, { body: { key: KEY, port: 9 } });
        const merged = cfgOverlay.loadConfigDoc(
            path.join(ROOT, 'src', 'config.json'), OVERLAY);
        check('the next start reads secure_clients from the merged config',
            JSON.stringify(cfgOverlay.entryValue(merged.secure_clients))
                === JSON.stringify([KEY]));
    } finally {
        procs.masterRunning = savedMasterRunning;
        cleanup();
    }
    console.log(failures ? `FAILED (${failures})` : 'OK');
    process.exitCode = failures ? 1 : 0;
}

main().catch((e) => {
    cleanup();
    console.log('  FAIL test crashed - ' + (e && e.stack || e));
    process.exitCode = 1;
});
