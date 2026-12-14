'use strict';

/**
 * The panel's address book of masters.
 *
 * The Worker tab has to list the masters a worker CAN use, not only the ones
 * that answer this second. The list used to be rebuilt from the live nodes
 * alone, and foreign addresses were learnt through a live master's
 * `/admin/peers`: stopping the one local master erased every foreign address
 * the worker could still work with.
 *
 * An address, once seen, stays in the book. A remembered one is shown as
 * "unreachable" until it answers again, is evicted by age (a month) or by size
 * (the same 64 the master keeps), or is removed by the operator.
 *
 * The book is a plain JSON file next to the process registry (`results/`).
 */

const fs = require('fs');
const path = require('path');

const MAX = 64;
const MAX_AGE_SEC = 30 * 24 * 3600;
const FILE = path.join(__dirname, '..', '..', 'results', 'panel_masters.json');

/** The book as {url: {last_seen (s), height, source}}; {} when there is none. */
function load(file = FILE) {
    let raw;
    try {
        raw = JSON.parse(fs.readFileSync(file, 'utf8'));
    } catch (e) {
        return {};                       // no file yet: the first run
    }
    const book = raw && raw.masters;
    if (!book || typeof book !== 'object') return {};
    const out = {};
    for (const [url, rec] of Object.entries(book)) {
        if (typeof url !== 'string' || !url || !rec || typeof rec !== 'object') {
            continue;
        }
        out[url] = {
            last_seen: Number(rec.last_seen) || 0,
            height: rec.height == null ? null : Number(rec.height),
            source: String(rec.source || ''),
        };
    }
    return out;
}

/** Write the book atomically (tmp + rename): a crash must not truncate it. */
function save(book, file = FILE) {
    const tmp = file + '.tmp';
    fs.mkdirSync(path.dirname(file), { recursive: true });
    fs.writeFileSync(tmp, JSON.stringify({ version: 1, masters: book }, null, 1));
    fs.renameSync(tmp, file);
}

/** The book after this discovery: seen addresses are refreshed, the rest kept. */
function merge(book, found, now = Date.now()) {
    const seen = Math.floor(now / 1000);
    const next = Object.assign({}, book || {});
    for (const [url, entry] of Object.entries(found || {})) {
        const prev = next[url] || {};
        const live = entry && entry.ok;
        next[url] = {
            last_seen: seen,
            height: live ? entry.height : (prev.height == null ? null : prev.height),
            source: String((entry && entry.source) || prev.source || ''),
        };
    }
    return evict(next, now);
}

/** Drop entries not seen for a month, and keep only the freshest MAX. */
function evict(book, now = Date.now()) {
    const nowSec = Math.floor(now / 1000);
    const fresh = Object.entries(book || {}).filter(([, rec]) =>
        nowSec - (Number(rec.last_seen) || 0) <= MAX_AGE_SEC);
    fresh.sort((a, b) => (Number(b[1].last_seen) || 0) - (Number(a[1].last_seen) || 0));
    return Object.fromEntries(fresh.slice(0, MAX));
}

/** Remember an address the operator typed (Worker tab -> Add manually). */
function remember(book, url, source = 'manual', now = Date.now()) {
    const next = Object.assign({}, book || {});
    if (!url) return next;
    const prev = next[url] || {};
    next[url] = {
        last_seen: Math.floor(now / 1000),
        height: prev.height == null ? null : prev.height,
        source: String(source || prev.source || 'manual'),
    };
    return evict(next, now);
}

/** Remove one address (the operator's cross on a remembered row). */
function forget(book, url) {
    const next = Object.assign({}, book || {});
    delete next[url];
    return next;
}

module.exports = { load, save, merge, evict, remember, forget, MAX, MAX_AGE_SEC, FILE };
