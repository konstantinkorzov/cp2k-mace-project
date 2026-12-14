#!/usr/bin/env node
'use strict';

/**
 * The panel's address book of masters (known_masters.js).
 *
 * The reported bug: stopping the only local master erased every FOREIGN master
 * from the Worker tab, because the list was rebuilt from the live nodes and a
 * foreign address was only learnt through a live master's /admin/peers. The book
 * keeps an address once seen: it is shown as "unreachable" (and can be removed
 * with the cross) until it answers again.
 *
 *   node test/test_known_masters.js
 */

const fs = require('fs');
const os = require('os');
const path = require('path');

const ROOT = path.join(__dirname, '..');
const book = require(path.join(ROOT, 'src', 'webserver', 'known_masters.js'));

let failed = 0;

function check(name, cond, detail) {
    if (cond) {
        console.log('  PASS ' + name);
    } else {
        failed += 1;
        console.log('  FAIL ' + name + (detail ? ' - ' + detail : ''));
    }
}

function tmpFile() {
    return path.join(fs.mkdtempSync(path.join(os.tmpdir(), 'km_')), 'book.json');
}

function main() {
    console.log('--- 1. an empty book is not an error ---');
    check('a missing file reads as {}', Object.keys(book.load(tmpFile())).length === 0);

    console.log('--- 2. save and load round trip ---');
    const file = tmpFile();
    book.save({ 'http://a:8000': { last_seen: 100, height: 7, source: 'this panel' } }, file);
    const loaded = book.load(file);
    check('the entry is there', loaded['http://a:8000']
        && loaded['http://a:8000'].height === 7, loaded);
    check('a broken file reads as {}', (() => {
        fs.writeFileSync(file, 'not json');
        return Object.keys(book.load(file)).length === 0;
    })());

    console.log('--- 3. merge refreshes what was seen and keeps the rest ---');
    const now = 1000 * 1000;
    const before = {
        'http://old:8000': { last_seen: 900, height: 3, source: 'master peer' },
        'http://a:8000': { last_seen: 900, height: 3, source: 'master peer' },
    };
    const after = book.merge(before, {
        'http://a:8000': { ok: true, height: 42, source: 'this panel' },
    }, now);
    check('the unseen foreign address is kept',
        Boolean(after['http://old:8000']), after);
    check('its height is not invented',
        after['http://old:8000'].height === 3, after['http://old:8000']);
    check('the seen one is refreshed',
        after['http://a:8000'].height === 42
        && after['http://a:8000'].last_seen === Math.floor(now / 1000),
        after['http://a:8000']);
    check('a dead answer keeps the old height',
        book.merge(before, { 'http://a:8000': { ok: false, height: null } }, now)
            ['http://a:8000'].height === 3);

    console.log('--- 4. bounds: size and age ---');
    const many = {};
    for (let i = 0; i < book.MAX + 10; i += 1) {
        many['http://h' + i + ':8000'] = { last_seen: 100 + i, height: i, source: '' };
    }
    const pruned = book.evict(many, 1000 * 1000);
    check('at most MAX entries', Object.keys(pruned).length === book.MAX,
        Object.keys(pruned).length);
    check('the freshest survive', pruned['http://h' + (book.MAX + 9) + ':8000']
        && !pruned['http://h0:8000'], Object.keys(pruned).slice(0, 2));
    const oldOne = { 'http://gone:8000': { last_seen: 1, height: 1, source: '' } };
    check('an address unseen for a month is forgotten',
        Object.keys(book.evict(oldOne, (book.MAX_AGE_SEC + 10) * 1000)).length === 0);

    console.log('--- 4b. a manual address is remembered and kept ---');
    const manualBook = book.remember(
        { 'http://old:8000': { last_seen: 900, height: 3, source: 'master peer' } },
        'http://manual:8000', 'manual', 1000 * 1000);
    check('the manual address is stored with its source',
          manualBook['http://manual:8000'].source === 'manual'
          && manualBook['http://manual:8000'].last_seen === 1000,
          manualBook['http://manual:8000']);
    check('the old address is not lost',
          Boolean(manualBook['http://old:8000']), manualBook);

    console.log('--- 5. the operator can forget one ---');
    const one = { 'http://a:8000': { last_seen: 1, height: 1, source: '' },
                  'http://b:8000': { last_seen: 1, height: 1, source: '' } };
    const left = book.forget(one, 'http://a:8000');
    check('the exact address is removed', !left['http://a:8000']
        && Boolean(left['http://b:8000']), left);
    check('another address is untouched',
        book.forget(one, 'http://c:8000')['http://b:8000'] !== undefined);

    console.log(failed ? '\nRESULT: FAIL ' + failed : '\nRESULT: PASS');
    process.exit(failed ? 1 : 0);
}

main();
