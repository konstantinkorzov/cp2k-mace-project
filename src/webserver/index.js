'use strict';

const path = require('path');
const g_constants = require('./constants');

const https = require('https');
const http = require('http');
const express = require('express');
const auth = require('./auth');

const app = express();

// Security headers (audit 5, I4). The panel can launch processes, open a
// wallet and edit config.json, so clickjacking and MIME substitution are
// closed by default. CSP allows inline scripts/styles: the pages (index.ejs)
// are built with one embedded <script>, there are no external CDNs.
app.use((req, res, next) => {
    res.setHeader('X-Content-Type-Options', 'nosniff');
    res.setHeader('X-Frame-Options', 'DENY');
    res.setHeader('Referrer-Policy', 'no-referrer');
    res.setHeader('Content-Security-Policy',
        "default-src 'self'; script-src 'self' 'unsafe-inline'; " +
        "style-src 'self' 'unsafe-inline'; img-src 'self' data:; " +
        "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'");
    next();
});

// --- Absolute project paths ---
// __dirname    = .../src/webserver
// PROJECT_ROOT = .../cp2k-mace-project
const PROJECT_ROOT = path.resolve(__dirname, '..', '..');
const RESULTS_DIR = path.join(PROJECT_ROOT, 'results');
const CONFIG_PATH = path.join(PROJECT_ROOT, 'src', 'config.json');
const WORKER_CONFIG_PATH = path.join(PROJECT_ROOT, 'src', 'worker.json');
const WALLET_CONFIG_PATH = path.join(PROJECT_ROOT, 'src', 'wallet.json');
const MAIN_SCRIPT = path.join(PROJECT_ROOT, 'src', 'master', 'main.py');
const LOG_FILE = path.join(PROJECT_ROOT, 'logs', 'master.log');
const PID_FILE = path.join(RESULTS_DIR, 'main.pid');
const STATUS_FILE = path.join(RESULTS_DIR, 'main.status.json');

app.locals.paths = {
    PROJECT_ROOT, RESULTS_DIR, CONFIG_PATH, WORKER_CONFIG_PATH, WALLET_CONFIG_PATH, MAIN_SCRIPT,
    LOG_FILE, PID_FILE, STATUS_FILE,
};

// urlencoded - only the login form (16 KB). The JSON parser is attached AFTER
// authentication: otherwise an unauthenticated POST to any path was parsed
// up to 8 MB (audit 13, L-1).
app.use(express.urlencoded({ extended: false, limit: '16kb' }));

app.set('view engine', 'ejs');
app.set('views', path.join(__dirname, 'views'));

// Panel language: English by default, Russian from the `lang` cookie.
// Must be installed before the routes so every view gets res.locals.T.
require('./i18n').install(app);

// Panel authentication: without sign-in only /login and /favicon.ico are available.
// The password (scrypt hash) lives in results/webui.db, see src/webadmin.py.
auth.init();
auth.register(app);
app.use(auth.middleware);

// JSON API - already after the session check.
app.use(express.json({ limit: '8mb' }));

// static files - already after the session check
app.use(express.static(path.join(__dirname, 'static_pages')));

app.use((err, req, res, next) => {
    console.error('Express error:', err);
    res.status(500).send('Something broke!');
});

require('./reqHandler.js').handle(app);

// --- HTTPS (if a certificate exists) and HTTP for simple entry ---
// Inside the container HTTPS must listen on all interfaces for a published
// port to work, but the SELF-SIGNED sign-in form must not face the LAN by
// default: `run.sh` publishes it on 127.0.0.1. A deployment that needs a
// public panel sets WEBUI_HTTPS_BIND explicitly (audit 2026-12-14, H-1).
const HTTPS_BIND = process.env.WEBUI_HTTPS_BIND || '0.0.0.0';
if (g_constants.SSL_options) {
    const httpsServer = https.createServer(g_constants.SSL_options, app);
    httpsServer.listen(g_constants.SSL_PORT, HTTPS_BIND, () => {
        console.log(`Panel (HTTPS): https://${HTTPS_BIND}:${g_constants.SSL_PORT}`);
        if (HTTPS_BIND !== '127.0.0.1' && HTTPS_BIND !== '::1') {
            console.warn('Panel HTTPS listens on ' + HTTPS_BIND + ': publish it on ' +
                'loopback (docker -p 127.0.0.1:8443:8443) unless remote access is intended');
        }
    });
} else {
    console.log('Panel (HTTPS) is not running: no certificate');
}

const HTTP_PORT = parseInt(process.env.WEBUI_PORT || '8080', 10);
// HTTP - loopback only: this is entry without TLS, and the panel password must
// not travel in clear text over a LAN. Need network access - deliberately set
// WEBUI_HTTP_BIND=0.0.0.0 (and remember: the password will go in clear text).
const HTTP_BIND = process.env.WEBUI_HTTP_BIND || '127.0.0.1';
http.createServer(app).listen(HTTP_PORT, HTTP_BIND, () => {
    console.log(`Panel (HTTP):  http://${HTTP_BIND}:${HTTP_PORT}`);
});
