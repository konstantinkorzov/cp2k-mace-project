'use strict';

/**
 * Runtime settings overlay for the panel.
 *
 * src/config.json and src/worker.json are tracked release defaults; operator
 * changes live in results/config.local.json and results/worker.local.json
 * (the same merge as dftnet/core/local_config.py on the Python side). The
 * tracked files stay clean, so signed-tag updates never conflict with local
 * settings.
 */

const fs = require('fs');
const path = require('path');
const { configJsonText } = require('./config_text');

function readJson(file) {
    try {
        const data = JSON.parse(fs.readFileSync(file, 'utf8'));
        return data && typeof data === 'object' && !Array.isArray(data) ? data : null;
    } catch (e) {
        return null;
    }
}

function isPlainObject(v) {
    return !!v && typeof v === 'object' && !Array.isArray(v);
}

function isConfigEntry(entry) {
    return isPlainObject(entry) && 'value' in entry && 'help' in entry
        && Object.keys(entry).length <= 3;
}

function entryValue(entry) {
    if (isPlainObject(entry) && 'value' in entry
        && Object.keys(entry).every((k) => k === 'value' || k === 'help')) {
        return entry.value;
    }
    return entry;
}

function clone(v) {
    return v === undefined ? undefined : JSON.parse(JSON.stringify(v));
}

function mergeValues(base, local) {
    if (isPlainObject(base) && isPlainObject(local)) {
        const out = {};
        for (const key of Object.keys(base)) {
            if (key === 'help') out[key] = base[key];
            else if (Object.prototype.hasOwnProperty.call(local, key)) {
                out[key] = mergeValues(base[key], local[key]);
            } else out[key] = base[key];
        }
        for (const key of Object.keys(local)) {
            if (!(key in out)) out[key] = local[key];
        }
        return out;
    }
    return local;
}

// Sections whose release defaults merge with a local override; other values
// (for example system.composition) are replaced whole.
const MERGE_SECTIONS = ['cluster'];

function mergeConfigDoc(baseDoc, overlayValues) {
    const base = isPlainObject(baseDoc) ? baseDoc : {};
    const overlay = isPlainObject(overlayValues) ? overlayValues : {};
    const out = {};
    for (const key of Object.keys(base)) {
        const entry = base[key];
        if (isConfigEntry(entry)) {
            let value = entry.value;
            if (Object.prototype.hasOwnProperty.call(overlay, key)) {
                value = MERGE_SECTIONS.includes(key)
                    ? mergeValues(value, overlay[key])
                    : clone(overlay[key]);
            }
            out[key] = { value, help: entry.help };
        } else if (Object.prototype.hasOwnProperty.call(overlay, key)) {
            out[key] = overlay[key];
        } else {
            out[key] = entry;
        }
    }
    for (const key of Object.keys(overlay)) {
        if (!(key in out)) out[key] = { value: overlay[key], help: 'local override' };
    }
    return out;
}

function loadConfigDoc(basePath, overlayPath) {
    return mergeConfigDoc(readJson(basePath) || {}, readJson(overlayPath) || {});
}

function loadWorkerDoc(basePath, overlayPath) {
    return mergeValues(readJson(basePath) || {}, readJson(overlayPath) || {});
}

function deepEqual(a, b) {
    if (isPlainObject(a) && isPlainObject(b)) {
        const ka = Object.keys(a);
        const kb = Object.keys(b);
        return ka.length === kb.length && ka.every((k) => (k in b) && deepEqual(a[k], b[k]));
    }
    if (Array.isArray(a) && Array.isArray(b)) {
        return a.length === b.length && a.every((x, i) => deepEqual(x, b[i]));
    }
    return a === b;
}

function diffValues(base, current) {
    if (deepEqual(base, current)) return { changed: false };
    if (isPlainObject(base) && isPlainObject(current)) {
        const out = {};
        let changed = false;
        for (const key of Object.keys(current)) {
            if (key === 'help' && key in base) continue;
            if (key in base) {
                const sub = diffValues(base[key], current[key]);
                if (sub.changed) { out[key] = sub.value; changed = true; }
            } else {
                out[key] = clone(current[key]);
                changed = true;
            }
        }
        return changed ? { changed: true, value: out } : { changed: false };
    }
    return { changed: true, value: clone(current) };
}

/** Overlay values for config.json: only keys that differ from the release. */
function overlayFromConfigDoc(baseDoc, incomingDoc, existingOverlay) {
    const base = isPlainObject(baseDoc) ? baseDoc : {};
    const inc = isPlainObject(incomingDoc) ? incomingDoc : {};
    const old = isPlainObject(existingOverlay) ? existingOverlay : {};
    const out = {};
    for (const key of Object.keys(base)) {
        if (!(key in inc)) continue;
        const baseVal = entryValue(base[key]);
        const incVal = entryValue(inc[key]);
        if (!deepEqual(baseVal, incVal)) out[key] = clone(incVal);
    }
    for (const key of Object.keys(inc)) {
        if (!(key in base)) out[key] = clone(entryValue(inc[key]));
    }
    for (const key of Object.keys(old)) {
        if (!(key in base) && !(key in inc)) out[key] = old[key];
    }
    return out;
}

/** Overlay values for worker.json (plain object, recursive diff). */
function overlayFromWorker(baseDoc, mergedDoc) {
    const d = diffValues(isPlainObject(baseDoc) ? baseDoc : {},
        isPlainObject(mergedDoc) ? mergedDoc : {});
    return d.changed ? d.value : {};
}

/** Canonical JSON atomically; keeps the owner (panel runs as root). */
function writeOverlay(file, doc, ownerFrom) {
    const dir = path.dirname(file);
    fs.mkdirSync(dir, { recursive: true });
    let st = null;
    try { st = fs.statSync(file); } catch (e) { st = null; }
    if (!st && ownerFrom) {
        try { st = fs.statSync(ownerFrom); } catch (e) { st = null; }
    }
    const tmp = file + '.tmp';
    fs.writeFileSync(tmp, configJsonText(doc), 'utf8');
    if (st) {
        try { fs.chownSync(tmp, st.uid, st.gid); } catch (e) { /* not root */ }
    }
    fs.renameSync(tmp, file);
}

module.exports = {
    readJson, mergeValues, mergeConfigDoc, loadConfigDoc, loadWorkerDoc,
    deepEqual, overlayFromConfigDoc, overlayFromWorker, writeOverlay,
    isConfigEntry, entryValue,
};
