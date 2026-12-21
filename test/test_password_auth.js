#!/usr/bin/env node
'use strict';

/**
 * The password-change page must not bypass sign-in.
 *
 * Audit 2026-12-21 A-1: auth.register() was mounted before auth.middleware(),
 * so GET/POST /password answered without a session, had no attempt limit and
 * issued a session cookie after a successful password check. This test checks
 * the middleware decision and the mount order in index.js.
 */

const fs = require('fs');
const path = require('path');

const ROOT = path.join(__dirname, '..');
const AUTH_DIR = path.join(ROOT, 'src', 'webserver');
const auth = require(path.join(AUTH_DIR, 'auth.js'));

let failed = 0;
function check(name, cond, detail) {
    if (cond) {
        console.log('  PASS ' + name);
    } else {
        failed += 1;
        console.log('  FAIL ' + name + (detail ? ' - ' + detail : ''));
    }
}

function runMiddleware(reqPath) {
    let redirect = null;
    let status = null;
    let nextCalled = false;
    const res = {
        redirect(url) { redirect = url; return res; },
        status(code) { status = code; return res; },
        json() { return res; },
        render() { return res; },
        setHeader() {},
    };
    auth.middleware({ path: reqPath, headers: {}, secure: false, ip: '127.0.0.1' },
        res, () => { nextCalled = true; });
    return { redirect, status, nextCalled };
}

const p = runMiddleware('/password');
check('/password without a session is redirected to /login',
    p.redirect === '/login' && !p.nextCalled && p.status === null,
    JSON.stringify(p));
const api = runMiddleware('/api/config');
check('/api without a session gets 401',
    api.status === 401 && !api.nextCalled, JSON.stringify(api));
const login = runMiddleware('/login');
check('/login remains public', login.nextCalled, JSON.stringify(login));
const lang = runMiddleware('/lang/ru');
check('/lang without a session is redirected to /login',
    lang.redirect === '/login' && !lang.nextCalled, JSON.stringify(lang));

const indexSrc = fs.readFileSync(path.join(AUTH_DIR, 'index.js'), 'utf8');
const mid = indexSrc.indexOf('app.use(auth.middleware)');
const reg = indexSrc.indexOf('auth.register(app)');
const i18n = indexSrc.indexOf("require('./i18n').install(app)");
check('auth.middleware is mounted before auth.register',
    mid >= 0 && reg >= 0 && mid < reg, `middleware=${mid} register=${reg}`);
check('i18n routes are mounted after auth.middleware and before auth.register',
    i18n > mid && i18n < reg, `middleware=${mid} i18n=${i18n} register=${reg}`);

const authSrc = fs.readFileSync(path.join(AUTH_DIR, 'auth.js'), 'utf8');
const start = authSrc.indexOf("app.post('/password'");
const end = authSrc.indexOf('function middleware');
const block = start >= 0 && end > start ? authSrc.slice(start, end) : '';
check('POST /password verifies the session inside the route too',
    /if \(!current\(req\)\)/.test(block));
check('POST /password is rate-limited like /login',
    /tooManyAttempts\(ip\)/.test(block) && /noteAttempt\(ip\)/.test(block));

if (failed) {
    console.log(`RESULT: FAIL (${failed} failed)`);
    process.exit(1);
}
console.log('RESULT: PASS');
