'use strict';

/**
 * Forget unreachable master addresses from every local setting (panel side).
 *
 * An address that did not answer for two days is removed from the panel's
 * address book (known_masters.js) and from the other files that still name it:
 * peers.json, peers_candidates.json, master_trust.json, worker_trust.json,
 * config.local.json (peers, trusted_masters), panel_processes.json and
 * peer_downtime.json. Matching is by normalized endpoint (scheme://host:port):
 * http://ip:8000 and ip:8000 are the same address, while a dead :9000 never
 * removes a live :8000 or its TOFU pin. Loopback (127.*, ::1, localhost) is
 * never removed automatically. The tracked release config.json is never
 * edited; an override in the local overlay is written instead.
 */

const fs = require('fs');
const path = require('path');
const cfgOverlay = require('./config_overlay');

const TWO_DAYS_SEC = 2 * 24 * 3600;

function hostOf(raw) {
    let s = String(raw == null ? '' : raw).trim();
    if (!s) return '';
    if (s.startsWith('push:')) s = s.slice(5).trim();
    if (!/^[a-z][a-z0-9+.-]*:\/\//i.test(s)) s = 'http://' + s;
    try {
        const u = new URL(s);
        return String(u.hostname || '').toLowerCase().replace(/\.$/, '');
    } catch (e) {
        return s.replace(/^\[|\]$/g, '').split(/[:/]/)[0].toLowerCase();
    }
}

function urlEndpoint(raw) {
    let s = String(raw == null ? '' : raw).trim().toLowerCase();
    if (!s) return '';
    if (s.startsWith('push:')) s = s.slice(5).trim();
    if (!/^[a-z][a-z0-9+.-]*:\/\//i.test(s)) s = 'http://' + s;
    try {
        const u = new URL(s);
        const scheme = u.protocol.toLowerCase();
        const port = u.port || (scheme === 'https:' ? '443' : '80');
        return `${scheme}//${u.hostname}:${port}`;
    } catch (e) {
        return s.replace(/\/+$/, '');
    }
}

function sameEndpoint(a, b) {
    const ea = urlEndpoint(a);
    return Boolean(ea) && ea === urlEndpoint(b);
}

function isLoopbackUrl(raw) {
    const ep = urlEndpoint(raw);
    try {
        const host = new URL(ep).hostname.replace(/^\[|\]$/g, '');
        return host === 'localhost' || host === '::1' || host === '0.0.0.0'
            || host.startsWith('127.') || host.startsWith('::ffff:127.');
    } catch (e) {
        return false;
    }
}

function trustedMatches(entry, target) {
    const raw = String(entry || '').trim();
    if (!raw) return false;
    if (raw.includes('://') || raw.includes(':')) return sameEndpoint(raw, target);
    if (hostOf(raw) !== hostOf(target)) return false;
    const ep = urlEndpoint(target);
    let port = '';
    try { port = new URL(ep).port || ''; } catch (e) { port = ''; }
    return ['80', '443', '8000'].includes(port);
}

function readAny(file) {
    try {
        return JSON.parse(fs.readFileSync(file, 'utf8'));
    } catch (e) {
        return null;
    }
}

function writeAny(file, data) {
    fs.mkdirSync(path.dirname(file), { recursive: true });
    const tmp = file + '.tmp';
    fs.writeFileSync(tmp, JSON.stringify(data, null, 2) + '\n', 'utf8');
    try {
        const st = fs.statSync(file);
        fs.chownSync(tmp, st.uid, st.gid);
    } catch (e) { /* new file or not root */ }
    fs.renameSync(tmp, file);
}

function entryValue(entry) {
    return cfgOverlay.isConfigEntry(entry) ? entry.value : entry;
}

function toList(value) {
    if (Array.isArray(value)) return value;
    if (typeof value === 'string') return value.split(/[\s,;]+/).filter(Boolean);
    return [];
}

/** Remove the hosts of `urls` from every saved address list. */
function forget(urls, opts = {}) {
    const root = opts.root || path.join(__dirname, '..', '..');
    const resultsRoot = opts.resultsRoot || path.join(root, 'results');
    const configPath = opts.configPath || path.join(root, 'src', 'config.json');
    const overlayPath = opts.overlayPath
        || path.join(resultsRoot, 'config.local.json');
    const rawList = (Array.isArray(urls) ? urls : [urls]).filter(Boolean);
    const targets = rawList.filter((u) => !isLoopbackUrl(u));
    const out = { hosts: [...new Set(targets.map(hostOf).filter(Boolean))],
                  changed: [] };
    if (!targets.length) {
        if (rawList.length) out.skipped = 'loopback';
        return out;
    }
    const gone = (value) => targets.some((t) => sameEndpoint(value, t));
    const file = (name) => path.join(resultsRoot, name);

    // Plain lists of URLs.
    for (const name of ['peers.json', 'peers_candidates.json']) {
        const data = readAny(file(name));
        if (!Array.isArray(data)) continue;
        const kept = data.filter((u) => !gone(u));
        if (kept.length !== data.length) {
            writeAny(file(name), kept);
            out.changed.push(name);
        }
    }

    // TOFU pins: {url: key}.
    for (const name of ['master_trust.json', 'worker_trust.json']) {
        const data = readAny(file(name));
        if (!data || typeof data !== 'object' || Array.isArray(data)) continue;
        let changed = false;
        for (const key of Object.keys(data)) {
            if (gone(key)) { delete data[key]; changed = true; }
        }
        if (changed) {
            writeAny(file(name), data);
            out.changed.push(name);
        }
    }

    // Saved process records: masters/peers arrays.
    const procPath = file('panel_processes.json');
    const procs = readAny(procPath);
    if (Array.isArray(procs)) {
        let changed = false;
        for (const rec of procs) {
            if (!rec || typeof rec !== 'object') continue;
            for (const key of ['masters', 'peers']) {
                if (!Array.isArray(rec[key])) continue;
                const kept = rec[key].filter((u) => !gone(u));
                if (kept.length !== rec[key].length) {
                    rec[key] = kept;
                    changed = true;
                }
            }
        }
        if (changed) {
            writeAny(procPath, procs);
            out.changed.push('panel_processes.json');
        }
    }

    // Panel address book (the caller usually saves its own evicted copy too).
    const bookPath = file('panel_masters.json');
    const book = readAny(bookPath);
    if (book && typeof book === 'object' && book.masters
            && typeof book.masters === 'object') {
        let changed = false;
        for (const url of Object.keys(book.masters)) {
            if (gone(url)) { delete book.masters[url]; changed = true; }
        }
        if (changed) {
            writeAny(bookPath, book);
            out.changed.push('panel_masters.json');
        }
    }

    // Master's persisted downtime book.
    const downPath = file('peer_downtime.json');
    const down = readAny(downPath);
    if (down && typeof down === 'object' && !Array.isArray(down)) {
        let changed = false;
        for (const url of Object.keys(down)) {
            if (gone(url)) { delete down[url]; changed = true; }
        }
        if (changed) {
            writeAny(downPath, down);
            out.changed.push('peer_downtime.json');
        }
    }

    // Operator settings: effective peers and trusted_masters, via the overlay.
    const baseDoc = cfgOverlay.readJson(configPath) || {};
    const overlay = cfgOverlay.readJson(overlayPath) || {};
    let ovChanged = false;
    const basePeers = toList(entryValue(baseDoc.peers)).map(String);
    const effPeers = Array.isArray(overlay.peers)
        ? overlay.peers.map(String) : basePeers;
    const keptPeers = effPeers.filter((u) => !gone(u));
    if (keptPeers.length !== effPeers.length) {
        if (cfgOverlay.deepEqual(keptPeers, basePeers)) delete overlay.peers;
        else overlay.peers = keptPeers;
        ovChanged = true;
    }
    const baseTrust = toList(entryValue(baseDoc.trusted_masters)).map(hostOf)
        .filter(Boolean);
    const effTrust = Object.prototype.hasOwnProperty.call(overlay, 'trusted_masters')
        ? toList(overlay.trusted_masters).map(hostOf).filter(Boolean)
        : baseTrust;
    const keptTrust = effTrust.filter(
        (h) => !targets.some((t) => trustedMatches(h, t)));
    if (keptTrust.length !== effTrust.length) {
        if (cfgOverlay.deepEqual(keptTrust, baseTrust)) {
            delete overlay.trusted_masters;
        } else {
            overlay.trusted_masters = keptTrust;
        }
        ovChanged = true;
    }
    if (ovChanged) {
        cfgOverlay.writeOverlay(overlayPath, overlay, configPath);
        out.changed.push('config.local.json');
    }
    return out;
}

function isSelfLike(host) {
    const h = String(host || '').toLowerCase();
    if (h === 'localhost' || h === '::1' || h === '0.0.0.0') return true;
    if (/^127\./.test(h) || /^10\./.test(h) || /^192\.168\./.test(h)
            || /^169\.254\./.test(h)) return true;
    const m = /^172\.(\d+)\./.exec(h);
    return Boolean(m && Number(m[1]) >= 16 && Number(m[1]) <= 31);
}

/**
 * Remove TOFU pins of hosts that are neither in `keepHosts` nor local/private.
 * They are leftovers of peers that were dropped before the cleanup existed.
 */
function pruneOrphanPins(opts, keepHosts) {
    const root = opts.root || path.join(__dirname, '..', '..');
    const resultsRoot = opts.resultsRoot || path.join(root, 'results');
    const keep = new Set([...(keepHosts || [])].map(hostOf).filter(Boolean));
    const changed = [];
    for (const name of ['master_trust.json', 'worker_trust.json']) {
        const file = path.join(resultsRoot, name);
        const data = readAny(file);
        if (!data || typeof data !== 'object' || Array.isArray(data)) continue;
        let touched = false;
        for (const key of Object.keys(data)) {
            const h = hostOf(key);
            if (!h || isSelfLike(h) || keep.has(h)) continue;
            delete data[key];
            touched = true;
        }
        if (touched) {
            writeAny(file, data);
            changed.push(name);
        }
    }
    return changed;
}

module.exports = { forget, pruneOrphanPins, hostOf, TWO_DAYS_SEC };
