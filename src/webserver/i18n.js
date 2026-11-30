'use strict';

// Panel localisation. English is the default; the Russian catalogue is the same
// data file the Python side uses (src/locales/ru.json), so one place holds all
// translated wording. The choice is kept in the `lang` cookie and restored on
// the next visit.

const fs = require('fs');
const path = require('path');

const FILE = path.join(__dirname, '..', 'locales', 'ru.json');
const LANGS = ['en', 'ru'];
const DEFAULT = 'en';

let cache = { mtimeMs: 0, data: {} };

function catalog() {
    try {
        const st = fs.statSync(FILE);
        if (st.mtimeMs !== cache.mtimeMs) {
            const raw = JSON.parse(fs.readFileSync(FILE, 'utf8'));
            cache = {
                mtimeMs: st.mtimeMs,
                data: raw && typeof raw === 'object' ? raw : {},
            };
        }
    } catch (e) {
        cache = { mtimeMs: 0, data: {} };
    }
    return cache.data;
}

function cookies(header) {
    const out = {};
    String(header || '').split(';').forEach((part) => {
        const i = part.indexOf('=');
        if (i > 0) {
            const k = part.slice(0, i).trim();
            const v = part.slice(i + 1).trim();
            if (k) out[k] = decodeURIComponent(v);
        }
    });
    return out;
}

function langOf(req) {
    const value = cookies(req.headers && req.headers.cookie).lang;
    return LANGS.includes(value) ? value : DEFAULT;
}

function t(lang, text) {
    const src = String(text);
    if (lang !== 'ru') return src;
    const value = catalog()[src];
    return typeof value === 'string' && value ? value : src;
}

function install(app) {
    app.use((req, res, next) => {
        const lang = langOf(req);
        res.locals.lang = lang;
        res.locals.T = (text) => t(lang, text);
        // The page script needs the same catalogue for strings built at runtime.
        res.locals.i18n = lang === 'ru' ? catalog() : {};
        next();
    });
    app.get('/lang/:lang', (req, res) => {
        const lang = LANGS.includes(req.params.lang) ? req.params.lang : DEFAULT;
        res.cookie('lang', lang, {
            httpOnly: true, sameSite: 'lax', maxAge: 365 * 24 * 3600 * 1000,
        });
        res.redirect('/');
    });
}

module.exports = { install, t, catalog, langOf, LANGS };
