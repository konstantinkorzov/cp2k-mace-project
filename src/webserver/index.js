'use strict';

const path = require('path');
const g_constants = require('./constants');

const https = require('https');
const http = require('http');
const express = require('express');
const auth = require('./auth');

const app = express();

// Заголовки безопасности (аудит-5, I4). Панель умеет запускать процессы,
// открывать кошелёк и править config.json, поэтому clickjacking и подмену
// MIME закрываем по умолчанию. CSP разрешает inline-скрипты/стили: страницы
// (index.ejs) собраны с одним встроенным <script>, внешних CDN нет.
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

// --- Абсолютные пути проекта ---
// __dirname    = .../src/webserver
// PROJECT_ROOT = .../cp2k-mace-project
const PROJECT_ROOT = path.resolve(__dirname, '..', '..');
const RESULTS_DIR = path.join(PROJECT_ROOT, 'results');
const CONFIG_PATH = path.join(PROJECT_ROOT, 'src', 'config.json');
const MAIN_SCRIPT = path.join(PROJECT_ROOT, 'src', 'master', 'main.py');
const LOG_FILE = path.join(RESULTS_DIR, 'main.log');
const PID_FILE = path.join(RESULTS_DIR, 'main.pid');
const STATUS_FILE = path.join(RESULTS_DIR, 'main.status.json');
const ARCHIVE_FILE = path.join(RESULTS_DIR, 'artifacts.zip');

app.locals.paths = {
    PROJECT_ROOT, RESULTS_DIR, CONFIG_PATH, MAIN_SCRIPT,
    LOG_FILE, PID_FILE, STATUS_FILE, ARCHIVE_FILE,
};

// urlencoded — только форма входа (16 КБ). JSON-парсер подключается ПОСЛЕ
// аутентификации: иначе неаутентифицированный POST на любой путь разбирался
// в 8 МБ (аудит-13, L-1).
app.use(express.urlencoded({ extended: false, limit: '16kb' }));

app.set('view engine', 'ejs');
app.set('views', path.join(__dirname, 'views'));

// Аутентификация панели: без входа доступны только /login и /favicon.ico.
// Пароль (scrypt-хэш) лежит в results/webui.db, см. src/webadmin.py.
auth.init();
auth.register(app);
app.use(auth.middleware);

// JSON API — уже после проверки сессии.
app.use(express.json({ limit: '8mb' }));

// статика — уже после проверки сессии
app.use(express.static(path.join(__dirname, 'static_pages')));

app.use((err, req, res, next) => {
    console.error('Express error:', err);
    res.status(500).send('Something broke!');
});

require('./reqHandler.js').handle(app);

// --- HTTPS (если есть сертификат) и HTTP для простого входа ---
if (g_constants.SSL_options) {
    const httpsServer = https.createServer(g_constants.SSL_options, app);
    httpsServer.listen(g_constants.SSL_PORT, () => {
        console.log(`Панель (HTTPS): https://127.0.0.1:${g_constants.SSL_PORT}`);
    });
} else {
    console.log('Панель (HTTPS) не запущена: нет сертификата');
}

const HTTP_PORT = parseInt(process.env.WEBUI_PORT || '8080', 10);
// HTTP — только loopback: это вход без TLS, и пароль панели не должен идти
// открытым текстом по LAN. Нужен доступ по сети — сознательно задайте
// WEBUI_HTTP_BIND=0.0.0.0 (и помните: пароль пойдёт открытым текстом).
const HTTP_BIND = process.env.WEBUI_HTTP_BIND || '127.0.0.1';
http.createServer(app).listen(HTTP_PORT, HTTP_BIND, () => {
    console.log(`Панель (HTTP):  http://${HTTP_BIND}:${HTTP_PORT}`);
});
