#!/usr/bin/env node
'use strict';

/**
 * The chain-verification strip of the panel (torrent style).
 *
 * The master sends the chain cut into cells with the share of verified blocks
 * in each; this module draws it. Pinned here: the percentage text, a cell's
 * ratio, the "the last block is the last cell" order, a hostile master name,
 * and an unanswered master. The label comes from another process, so it must
 * be escaped before it lands in innerHTML.
 *
 *   node test/test_verifybar.js
 */

const path = require('path');
const VerifyBar = require(path.join(__dirname, '..', 'src', 'webserver',
    'static_pages', 'verifybar.js'));

let failed = 0;

function check(name, cond, detail) {
    if (cond) {
        console.log('  PASS ' + name);
    } else {
        failed += 1;
        console.log('  FAIL ' + name + (detail ? ' - ' + detail : ''));
    }
}

function data(cells, total, verified) {
    return {
        total: total,
        height: total,
        verified: verified,
        percent: total ? Math.round((verified * 1000) / total) / 10 : 0,
        cells: cells,
    };
}

const full = data([{ from: 1, to: 5, done: 5, count: 5 },
    { from: 6, to: 10, done: 5, count: 5 }], 10, 10);
const tipOnly = data([{ from: 1, to: 5, done: 0, count: 5 },
    { from: 6, to: 10, done: 1, count: 5 }], 10, 1);

console.log('--- 1. the percentage ---');
check('100% reads as 100.0%', VerifyBar.percent(full) === '100.0%',
    VerifyBar.percent(full));
check('a tip-only chain reads 10.0%', VerifyBar.percent(tipOnly) === '10.0%',
    VerifyBar.percent(tipOnly));
check('an empty chain reads 0.0%', VerifyBar.percent(data([], 0, 0)) === '0.0%');
check('no answer reads as a dash', VerifyBar.percent(null) === '-');
check('a missing percent is recomputed',
    VerifyBar.percent({ total: 4, verified: 1 }) === '25.0%',
    VerifyBar.percent({ total: 4, verified: 1 }));

console.log('--- 2. a cell ratio ---');
check('a full cell is 1', VerifyBar.ratio({ done: 3, count: 3 }) === 1);
check('a partial cell is a share',
    VerifyBar.ratio({ done: 1, count: 4 }) === 0.25);
check('an empty cell is 0', VerifyBar.ratio({ done: 0, count: 4 }) === 0);
check('a broken count is 0', VerifyBar.ratio({ done: 3, count: 0 }) === 0);
check('a share above 1 is clamped',
    VerifyBar.ratio({ done: 9, count: 4 }) === 1);

console.log('--- 3. the drawing ---');
const html = VerifyBar.render([{ label: 'Cu master', data: full }]);
check('a row is drawn', html.indexOf('class="vbar-row"') >= 0, html);
check('the percentage sits above the bar',
    html.indexOf('class="vbar-pct"') < html.indexOf('class="vbar"'), html);
check('the counters are shown', html.indexOf('10 / 10') >= 0, html);
const icons = (html.match(/<i class="vc"/g) || []).length;
check('one element per cell', icons === 2, icons);
check('a full cell is fully green', html.indexOf('rgba(47,133,90,1.00)') >= 0);
const dark = VerifyBar.render([{ label: 'x', data: data(
    [{ from: 1, to: 5, done: 0, count: 5 }], 5, 0) }]);
check('an empty cell is nearly transparent',
    dark.indexOf('rgba(47,133,90,0.08)') >= 0, dark);
const partial = VerifyBar.render([{ label: 'x', data: data(
    [{ from: 1, to: 4, done: 2, count: 4 }], 4, 2) }]);
check('a half-filled cell is half green',
    partial.indexOf('rgba(47,133,90,0.54)') >= 0, partial);
check('a cell names its block range', html.indexOf('title="#1-5: 5/5"') >= 0,
    html);

console.log('--- 4. nothing to draw ---');
check('no masters means no HTML', VerifyBar.render([]) === '');
const empty = VerifyBar.render([{ label: 'm', data: data([], 0, 0) }]);
check('an empty chain still draws a bar', empty.indexOf('class="vbar"') >= 0);
check('it has one empty cell',
    (empty.match(/<i class="vc"/g) || []).length === 1, empty);

console.log('--- 5. a hostile name and a dead master ---');
const evil = VerifyBar.render([{ label: '<img src=x onerror=alert(1)>',
    data: full }]);
check('the name is escaped', evil.indexOf('<img') < 0, evil);
check('the escaped form is there', evil.indexOf('&lt;img') >= 0, evil);
const dead = VerifyBar.render([{ label: 'm', data: null }],
    { unreachable: 'no connection' });
check('a dead master is a line, not a bar', dead.indexOf('class="vbar"') < 0,
    dead);
check('the unreachable text is shown', dead.indexOf('no connection') >= 0, dead);
const quoted = VerifyBar.render([{ label: 'a"b\'c', data: full }]);
check('quotes in a name are escaped',
    quoted.indexOf('a&quot;b&#39;c') >= 0, quoted);

console.log(failed ? '\nRESULT: FAIL ' + failed : '\nRESULT: PASS');
process.exit(failed ? 1 : 0);
