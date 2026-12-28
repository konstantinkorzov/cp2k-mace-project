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
 * An address, once seen, stays in the book until it has not answered for two
 * days (MAX_AGE_SEC): then reqHandler forgets it from every setting and hides
 * it in the panel. `last_seen` is the last successful answer; `down_since` is
 * the first failure (for an address that never answered, it starts when first
 * probed). The book is a plain JSON file next to the process registry
 * (`results/`).
 */

const fs = require('fs');
const path = require('path');

const MAX = 64;
const MAX_AGE_SEC = 2 * 24 * 3600;
const FILE = path.join(__dirname, '..', '..', 'results', 'panel_masters.json');

/** The book as {url: {last_seen (s), down_since (s), height, source}}; {} when there is none. */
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
            down_since: Number(rec.down_since) || 0,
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

/** Loopback/local control addresses are this node itself, never a dead peer. */
function isLocalHost(value) {
    const host = String(value || '').trim().toLowerCase();
    return host === 'localhost' || host === '::1' || host === '0.0.0.0'
        || host.startsWith('127.');
}

/** Is the URL a loopback address? */
function isLocalUrl(url) {
    try {
        const s = String(url || '');
        const u = new URL(/^[a-z][a-z0-9+.-]*:\/\//i.test(s) ? s : 'http://' + s);
        return isLocalHost(u.hostname);
    } catch (e) {
        return false;
    }
}

/** When did this address stop being reachable? (seconds) */
function unreachableSince(rec) {
    const down = Number((rec || {}).down_since) || 0;
    if (down > 0) return down;
    return Number((rec || {}).last_seen) || 0;
}

/** The book after this discovery: answered addresses refreshed, the rest kept. */
function merge(book, found, now = Date.now()) {
    const seen = Math.floor(now / 1000);
    const next = Object.assign({}, book || {});
    for (const [url, entry] of Object.entries(found || {})) {
        const prev = next[url] || {};
        const live = Boolean(entry && entry.ok);
        if (live) {
            next[url] = {
                last_seen: seen,
                down_since: 0,
                height: entry.height == null ? null : Number(entry.height),
                source: String((entry && entry.source) || prev.source || ''),
            };
        } else {
            const last = Number(prev.last_seen) || 0;
            const down = Number(prev.down_since) || 0;
            // A previously seen address has been down since its last answer;
            // a never-seen one starts its two-day clock now.
            const since = down || last || seen;
            next[url] = {
                last_seen: last,
                down_since: since,
                height: prev.height == null ? null : Number(prev.height),
                source: String((entry && entry.source) || prev.source || ''),
            };
        }
    }
    return evict(next, now);
}

/** URLs that have been unreachable longer than MAX_AGE_SEC (seconds). */
function stale(book, now = Date.now()) {
    const nowSec = Math.floor(now / 1000);
    return Object.entries(book || {}).filter(([url, rec]) => {
        if (isLocalUrl(url)) return false;
        const since = unreachableSince(rec);
        return since > 0 && nowSec - since > MAX_AGE_SEC;
    }).map(([url]) => url);
}

/** Drop entries unreachable for two days, and keep only the freshest MAX. */
function evict(book, now = Date.now()) {
    const nowSec = Math.floor(now / 1000);
    const fresh = Object.entries(book || {}).filter(([url, rec]) => {
        if (isLocalUrl(url)) return true;
        const since = unreachableSince(rec);
        return !(since > 0 && nowSec - since > MAX_AGE_SEC);
    });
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
        down_since: 0,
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

module.exports = {
    load, save, merge, evict, stale, unreachableSince, remember, forget,
    isLocalHost, isLocalUrl, MAX, MAX_AGE_SEC, FILE,
};
