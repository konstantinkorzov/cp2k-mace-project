'use strict';

// Panel localisation. English is the default; the Russian catalogue is the same
// data file the Python side uses (src/locales/ru.json), so one place holds all
// translated wording. The choice is kept in the `lang` cookie and restored on
// the next visit.

const fs = require('fs');
const path = require('path');

const { configJsonText } = require('./config_text');

const FILE = path.join(__dirname, '..', 'locales', 'ru.json');
const CONFIG = path.join(__dirname, '..', 'config.json');
const CONFIG_OVERLAY = path.join(__dirname, '..', '..', 'results', 'config.local.json');
const cfgOverlay = require('./config_overlay');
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

function configLang() {
    try {
        const raw = cfgOverlay.loadConfigDoc(CONFIG, CONFIG_OVERLAY);
        const entry = raw && raw.language;
        const value = entry && typeof entry === 'object' && 'value' in entry
            ? entry.value : entry;
        return LANGS.includes(String(value)) ? String(value) : null;
    } catch (e) {
        return null;
    }
}

function saveConfigLang(lang, configPath = CONFIG, overlayPath = CONFIG_OVERLAY) {
    // The cookie controls this panel; the overlay controls the master, worker
    // and the next panel start. The tracked src/config.json stays clean.
    try {
        const base = cfgOverlay.readJson(configPath) || {};
        const over = cfgOverlay.readJson(overlayPath) || {};
        const entry = base && base.language;
        const baseLang = entry && typeof entry === 'object' && 'value' in entry
            ? entry.value : entry;
        if (String(baseLang) === String(lang)) delete over.language;
        else over.language = lang;
        cfgOverlay.writeOverlay(overlayPath, over, path.dirname(overlayPath));
    } catch (e) {
        // The cookie still changes the panel; the overlay is simply not writable.
    }
}

function langOf(req) {
    const value = cookies(req.headers && req.headers.cookie).lang;
    if (LANGS.includes(value)) return value;
    // No cookie yet: the saved file is the initial choice, then English.
    return configLang() || DEFAULT;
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
        saveConfigLang(lang);
        res.redirect('/');
    });
}

module.exports = { install, t, catalog, langOf, LANGS, saveConfigLang };
