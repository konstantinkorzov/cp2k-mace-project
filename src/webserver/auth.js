'use strict';

/**
 * Panel authentication: password login, scrypt hash in SQLite (results/webui.db).
 * The password is passed to Python only through env (not argv, otherwise visible in `ps`).
 */

const crypto = require('crypto');
const fs = require('fs');
const path = require('path');
const { execFile } = require('child_process');

const PROJECT_ROOT = path.resolve(__dirname, '..', '..');
const RESULTS_DIR = path.join(PROJECT_ROOT, 'results');
const SCRIPT = path.join(PROJECT_ROOT, 'src', 'webadmin.py');

const COOKIE = 'webui_session';
const TTL_MS = 12 * 60 * 60 * 1000;     // 12 hours
const LOGIN_MAX = 5;                    // attempts
const LOGIN_WINDOW_MS = 60 * 1000;      // per minute

const sessions = new Map();             // token -> {user, exp}
const attempts = new Map();             // ip -> [timestamps]
const ATTEMPTS_MAX = 10_000;            // map cap: IPs come and go

// Without a cap the map grew with every new IP (botnet brute force) while old
// records were never removed: a panel memory leak (audit 10, L7).
function pruneAttempts(now) {
    if (attempts.size <= ATTEMPTS_MAX) return;
    for (const [ip, arr] of attempts) {
        if (!arr.length || now - arr[arr.length - 1] > LOGIN_WINDOW_MS) {
            attempts.delete(ip);
        }
        if (attempts.size <= ATTEMPTS_MAX) return;
    }
    while (attempts.size > ATTEMPTS_MAX) {
        attempts.delete(attempts.keys().next().value);
    }
}

function runAdmin(args, env) {
    return new Promise((resolve) => {
        execFile('python3', [SCRIPT].concat(args), {
            cwd: PROJECT_ROOT,
            env: Object.assign({}, process.env, env || {}),
            timeout: 30000,
        }, (err, stdout) => {
            let out = null;
            try { out = JSON.parse(String(stdout || '').trim()); } catch (e) { out = null; }
            if (!out) {
                out = { ok: false, error: (err && err.message) || 'webadmin.py: empty response' };
            }
            resolve(out);
        });
    });
}

async function init() {
    const out = await runAdmin(['init', '--root', RESULTS_DIR, '--name', 'admin']);
    if (!out.ok) {
        console.error('Panel: failed to initialise the administrator:', out.error);
        return;
    }
    if (out.created && out.password) {
        // Do NOT print the password into the container log (audit, L4): logs go
        // to journald/CI and are copied with reports. It is written only to a
        // 0600 file, and if the file cannot be written we ask for the password via env.
        const file = path.join(RESULTS_DIR, 'webui_admin_password.txt');
        try {
            fs.writeFileSync(file, out.password + '\n', { mode: 0o600 });
            console.log(`Panel: admin created, password written to ${file} (0600)`);
        } catch (e) {
            console.error('Panel: admin created, but the password file could not be written ' +
                `(${e.message}). Set WEBUI_ADMIN_PASSWORD and recreate admin.`);
        }
    } else if (out.created) {
        console.log('Panel: admin created from WEBUI_ADMIN_PASSWORD');
    }
}

// ---------- sessions ----------

function setCookie(res, req, token, maxAgeSec) {
    const secure = req.secure ? '; Secure' : '';
    res.setHeader('Set-Cookie',
        `${COOKIE}=${token}; Path=/; HttpOnly; SameSite=Strict; ` +
        `Max-Age=${maxAgeSec}${secure}`);
}

function tokenOf(req) {
    const raw = String(req.headers.cookie || '');
    for (const part of raw.split(';')) {
        const idx = part.indexOf('=');
        if (idx < 0) continue;
        if (part.slice(0, idx).trim() === COOKIE) {
            return decodeURIComponent(part.slice(idx + 1).trim());
        }
    }
    return null;
}

function current(req) {
    const token = tokenOf(req);
    if (!token) return null;
    const rec = sessions.get(token);
    if (!rec) return null;
    if (rec.exp < Date.now()) {
        sessions.delete(token);
        return null;
    }
    return rec;
}

function issue(req, res, user) {
    const token = crypto.randomBytes(32).toString('hex');
    sessions.set(token, { user, exp: Date.now() + TTL_MS });
    setCookie(res, req, token, Math.floor(TTL_MS / 1000));
}

// ---------- brute-force protection ----------

function tooManyAttempts(ip) {
    const now = Date.now();
    pruneAttempts(now);
    const arr = (attempts.get(ip) || []).filter((t) => now - t < LOGIN_WINDOW_MS);
    attempts.set(ip, arr);
    return arr.length >= LOGIN_MAX;
}

function noteAttempt(ip) {
    const arr = attempts.get(ip) || [];
    arr.push(Date.now());
    attempts.set(ip, arr);
}

// ---------- routes ----------

function register(app) {
    app.get('/login', (req, res) => {
        if (current(req)) return res.redirect('/');
        res.render('pages/login', { error: null });
    });

    app.post('/login', async (req, res) => {
        const ip = req.ip || 'unknown';
        if (tooManyAttempts(ip)) {
            return res.status(429).render('pages/login', {
                error: 'too many attempts - wait a minute',
            });
        }
        const password = String((req.body && req.body.password) || '');
        const out = await runAdmin(['check', '--root', RESULTS_DIR, '--name', 'admin'],
                                   { WEBUI_PASSWORD: password });
        if (!out.ok) {
            noteAttempt(ip);
            return res.status(401).render('pages/login', {
                error: 'wrong password',
            });
        }
        attempts.delete(ip);
        issue(req, res, 'admin');
        // The password from the file is no longer needed: after the first login it
        // only lies in clear text (audit 12, L-03).
        try {
            fs.unlinkSync(path.join(RESULTS_DIR, 'webui_admin_password.txt'));
        } catch (e) { /* no file - already removed */ }
        res.redirect('/');
    });

    app.get('/logout', (req, res) => {
        const token = tokenOf(req);
        if (token) sessions.delete(token);
        setCookie(res, req, '', 0);
        res.redirect('/login');
    });

    app.get('/password', (req, res) => {
        if (!current(req)) return res.redirect('/login');
        res.render('pages/password', { error: null, ok: null });
    });

    app.post('/password', async (req, res) => {
        if (!current(req)) {
            return res.status(401).render('pages/login',
                { error: 'sign-in required' });
        }
        const ip = req.ip || 'unknown';
        if (tooManyAttempts(ip)) {
            return res.status(429).render('pages/password', {
                error: 'too many attempts - wait a minute', ok: null,
            });
        }
        const body = req.body || {};
        const oldP = String(body.old_password || '');
        const newP = String(body.new_password || '');
        const confirm = String(body.confirm_password || '');
        const render = (error, ok) => res.render('pages/password', { error, ok });

        if (newP.length < 8) return render('new password is shorter than 8 characters', null);
        if (newP !== confirm) return render('passwords do not match', null);

        const out = await runAdmin(['passwd', '--root', RESULTS_DIR, '--name', 'admin'],
                                   { WEBUI_OLD_PASSWORD: oldP, WEBUI_NEW_PASSWORD: newP });
        if (!out.ok) {
            noteAttempt(ip);
            return render(out.error || 'could not change the password', null);
        }
        attempts.delete(ip);

        // after a password change old sessions are invalid
        sessions.clear();
        issue(req, res, 'admin');
        return render(null, 'password changed');
    });
}

function middleware(req, res, next) {
    if (req.path === '/login' || req.path === '/favicon.ico') return next();
    if (current(req)) return next();
    if (req.path.startsWith('/api/')) {
        return res.status(401).json({ ok: false, error: 'sign-in required' });
    }
    return res.redirect('/login');
}

module.exports = { init, register, middleware };
