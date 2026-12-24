#!/usr/bin/env node
'use strict';

/** The panel's localhost JSON poll must not buffer an unbounded reply. */

const http = require('http');
const procs = require('../src/webserver/procs.js');

let failed = 0;
function check(name, cond, detail) {
    if (cond) console.log('  PASS ' + name);
    else { failed += 1; console.log('  FAIL ' + name + (detail ? ' - ' + detail : '')); }
}

function serve(handler) {
    return new Promise((resolve) => {
        const srv = http.createServer(handler);
        srv.listen(0, '127.0.0.1', () => resolve(srv));
    });
}

(async () => {
    const small = await serve((req, res) => {
        res.writeHead(200, { 'content-type': 'application/json' });
        res.end('{"ok":true}');
    });
    const port1 = small.address().port;
    const ok = await procs.getJson(`http://127.0.0.1:${port1}/x`);
    check('a small JSON body is parsed', ok && ok.ok === true, JSON.stringify(ok));
    small.close();

    const big = await serve((req, res) => {
        res.writeHead(200, { 'content-type': 'application/json' });
        res.write('"');
        const chunk = 'x'.repeat(64 * 1024);
        let sent = 0;
        const pump = () => {
            while (sent < 4 * 1024 * 1024) {
                sent += chunk.length;
                if (!res.write(chunk)) { res.once('drain', pump); return; }
            }
            res.end('"');
        };
        pump();
    });
    const port2 = big.address().port;
    const huge = await procs.getJson(`http://127.0.0.1:${port2}/x`);
    check('a body over the cap resolves to null', huge === null,
        JSON.stringify(huge));
    big.close();
    console.log(failed ? 'FAILED (' + failed + ')' : 'OK');
    process.exit(failed ? 1 : 0);
})();
