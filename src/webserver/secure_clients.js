'use strict';

/**
 * Trusted client keys (secure_clients) edited from the panel.
 *
 * A key is an X25519 public key (64 hex) of a panel/exchanger allowed to call
 * the master over the sealed channel (read-only routes, known-sender replay
 * share, its own byte budget). A running master is changed through its admin
 * API (/admin/secure-clients): the live list updates immediately, the change
 * is saved in results/config.local.json and audit-logged. With the master
 * stopped the panel edits the same overlay; the next start loads it. Keys from
 * the environment (MASTER_SECURE_CLIENTS) are shown as env and cannot be
 * removed here.
 */

const HEX64_RE = /^[0-9a-f]{64}$/;

/** String/list of keys -> unique lower-case 64-hex keys (junk dropped). */
function normalizeList(raw) {
    let items;
    if (Array.isArray(raw)) items = raw;
    else if (typeof raw === 'string') items = raw.replace(/[,;\n]/g, ' ').split(/\s+/);
    else items = [];
    const out = [];
    for (const item of items) {
        const key = String(item || '').trim().toLowerCase();
        if (HEX64_RE.test(key) && !out.includes(key)) out.push(key);
    }
    return out;
}

/** Trim + lower-case one key, or '' when it is not exactly 64 hex. */
function validKey(raw) {
    const key = String(raw || '').trim().toLowerCase();
    return HEX64_RE.test(key) ? key : '';
}

/** Add one key to a normalised list: validation errors instead of silence. */
function addToList(list, rawKey) {
    const key = validKey(rawKey);
    if (!key) {
        return { ok: false, code: 400,
            error: 'a public key must be exactly 64 hex characters (0-9, a-f)' };
    }
    const keys = normalizeList(list);
    if (keys.includes(key)) {
        return { ok: false, code: 409,
            error: 'this key is already in the trusted list' };
    }
    return { ok: true, key, keys: keys.concat([key]) };
}

/** Remove one key from a normalised list. */
function removeFromList(list, rawKey) {
    const key = validKey(rawKey);
    if (!key) {
        return { ok: false, code: 400,
            error: 'a public key must be exactly 64 hex characters (0-9, a-f)' };
    }
    const keys = normalizeList(list);
    if (!keys.includes(key)) {
        return { ok: false, code: 404,
            error: 'this key is not in the trusted list' };
    }
    return { ok: true, key, keys: keys.filter((k) => k !== key) };
}

/** Error text from a master/panel JSON answer (FastAPI detail or fallback). */
function detailText(body, fallback) {
    try {
        const data = JSON.parse(String(body || ''));
        if (data && typeof data.detail === 'string') return data.detail;
        if (data && data.detail && typeof data.detail.message === 'string') {
            return data.detail.message;
        }
        if (data && typeof data.error === 'string') return data.error;
    } catch (e) { /* raw body */ }
    return fallback;
}

module.exports = { normalizeList, validKey, addToList, removeFromList, detailText };
