'use strict';

const fs = require('fs');
const os = require('os');
const path = require('path');
const http = require('http');
const { execFile, spawn } = require('child_process');

const presets = require('./presets');
const Money = require('./static_pages/money.js');
const procs = require('./procs');
const maceReport = require('./mace_report');
const update = require('./update');
const { configJsonText } = require('./config_text');
const cfgOverlay = require('./config_overlay');
const knownMasters = require('./known_masters');
const masterCleanup = require('./master_cleanup');
const secureClients = require('./secure_clients');

// ==================== helpers ====================

function fetchJson(url, timeoutMs = 2500) {
    return new Promise((resolve) => {
        const req = http.get(url, { timeout: timeoutMs }, (res) => {
            let body = '';
            res.on('data', (chunk) => { body += chunk; });
            res.on('end', () => {
                if (res.statusCode >= 200 && res.statusCode < 300) {
                    try { resolve(JSON.parse(body)); } catch (e) { resolve(null); }
                } else {
                    resolve(null);
                }
            });
        });
        req.on('timeout', () => { req.destroy(); resolve(null); });
        req.on('error', () => resolve(null));
    });
}

function runPython(args, env, timeoutMs = 60000) {
    return new Promise((resolve) => {
        execFile('python3', args, {
            cwd: procs.ROOT,
            env: Object.assign({}, process.env, env || {}),
            maxBuffer: 8 * 1024 * 1024,
            timeout: timeoutMs,
        }, (err, stdout, stderr) => {
            const text = String(stdout || '').trim();
            let parsed = null;
            try { parsed = JSON.parse(text); } catch (e) { parsed = null; }
            if (parsed) return resolve(parsed);
            let why = (stderr || '').trim();
            if (!why && err && err.killed) {
                // A timeout killed the command: the raw "Command failed: python3 ..."
                // said nothing about what happened (the wallet syncs its chain
                // view inside the call, so the first open after an idle period
                // is the slow one).
                why = `timed out after ${Math.round(timeoutMs / 1000)} s`;
            }
            resolve({
                ok: false,
                error: why || (err && err.message) || 'empty response',
            });
        });
    });
}

function isInsideRoot(p) {
    const abs = path.resolve(p);
    return abs === procs.ROOT || abs.startsWith(procs.ROOT + path.sep);
}

function postJson(url, payload, method = 'POST', timeoutMs = 4000) {
    return new Promise((resolve) => {
        const body = payload === null ? '' : JSON.stringify(payload);
        const req2 = http.request(url, {
            method,
            headers: { 'content-type': 'application/json', 'content-length': Buffer.byteLength(body) },
            timeout: timeoutMs,
        }, (r) => {
            let data = '';
            r.on('data', (c) => { data += c; });
            r.on('end', () => resolve({ status: r.statusCode, body: data }));
        });
        req2.on('timeout', () => { req2.destroy(); resolve({ status: 0, body: '' }); });
        req2.on('error', () => resolve({ status: 0, body: '' }));
        req2.write(body);
        req2.end();
    });
}

const normaliseUrl = (u) => String(u || '').trim().replace(/\/+$/, '');
let _lastGossip = 0;

function bad(res, code, message) {
    return res.status(code).json({ ok: false, error: message });
}

// ==================== routes ====================

exports.handle = function (app) {
    global.paths = app.locals.paths;

    app.get('/', onMain);

    // legacy panel endpoints of main.py (kept for compatibility)
    app.get('/api/elements', onGetElements);
    app.get('/api/hardware', onHardware);
    app.get('/api/config', onGetConfig);
    app.post('/api/config', onSaveConfig);
    app.get('/api/worker/config', onGetWorkerConfig);
    app.post('/api/worker/config', onSaveWorkerConfig);
    app.get('/api/status', onStatus);
    app.get('/api/verified', onVerified);
    app.get('/api/update/check', onUpdateCheck);
    app.get('/api/update/status', onUpdateStatus);
    app.post('/api/update/run', onUpdateRun);
    app.get('/api/cluster', onClusterStatus);
    app.get('/api/log', onLog);

    // new: processes
    app.get('/api/overview', onOverview);
    app.post('/api/master/start', onMasterStart);
    app.post('/api/worker/start', onWorkerStart);
    app.post('/api/worker/restart', onWorkerRestart);
    app.post('/api/worker/reset', onWorkerReset);
    app.post('/api/process/stop', onProcessStop);
    app.get('/api/process/log', onProcessLog);
    app.get('/api/cp2k/log', onCp2kLog);
    app.get('/api/master/cp2k/log', onMasterCp2kLog);

    // master network
    app.get('/api/network', onNetwork);
    app.post('/api/network/add', onNetworkAdd);
    app.post('/api/network/forget', onNetworkForget);
    app.get('/api/forks', onForks);
    app.get('/api/master/trust', onMasterTrust);
    app.get('/api/master/node-keys', onMasterNodeKeys);
    app.post('/api/master/peers', onMasterPeers);
    app.get('/api/master/secure-clients', onMasterSecureClients);
    app.post('/api/master/secure-clients', onMasterSecureClientAdd);
    app.post('/api/master/secure-clients/remove', onMasterSecureClientRemove);
    // worker trust book (worker_trust.json): pinned master node keys
    app.get('/api/worker/trust', onWorkerTrust);
    app.post('/api/worker/trust/rekey', onWorkerTrustRekey);

    // wallet
    app.post('/api/wallet/info', onWalletInfo);
    app.post('/api/wallet/chains', onWalletChains);
    app.post('/api/wallet/list', onWalletList);
    app.post('/api/wallet/create', onWalletCreate);
    app.post('/api/wallet/import', onWalletImport);
    app.post('/api/wallet/recovery', onWalletRecovery);
    app.post('/api/wallet/send', onWalletSend);
    app.post('/api/wallet/passwd', onWalletPasswd);
    app.post('/api/wallet/newkey', onWalletNewKey);
    app.post('/api/wallet/tx', onWalletTx);
    app.post('/api/wallet/confirmations', onWalletConfirmations);

    // local block explorer
    app.get('/api/explorer/chains', onExplorerChains);
    app.post('/api/explorer/chains', onExplorerChains);
    app.get('/api/explorer/recent', onExplorerRecent);
    app.post('/api/explorer/recent', onExplorerRecent);
    app.get('/api/explorer/search', onExplorerSearch);
    app.post('/api/explorer/search', onExplorerSearch);
    app.post('/api/explorer/refresh', onExplorerRefreshStart);
    app.get('/api/explorer/refresh', onExplorerRefreshStatus);

    // MACE
    app.get('/api/mace/plan', onMacePlan);
    app.post('/api/mace/run', onMaceRun);
    app.post('/api/mace/stop', onProcessStop);
    app.get('/api/mace/final', onMaceFinal);
    app.post('/api/mace/pause', onMacePause);
    app.post('/api/mace/retry', onMaceRetry);
    app.get('/api/mace/report', onMaceReportInfo);
    app.get('/mace/report', onMaceReportPage);
};

function onMain(req, res) {
    // lang/T/i18n come from the i18n middleware (cookie `lang`, English default).
    // The page carries its JS inline; without no-store a tab opened before an
    // update keeps the old script (fields from worker.json render with the
    // fallback label and no help). Always revalidate the panel page.
    res.setHeader('Cache-Control', 'no-store');
    res.render('pages/index');
}

// ---------- Overview ----------

async function masterInfo(rec) {
    const base = `http://127.0.0.1:${rec.port}`;
    const [height, queue, status, peers] = await Promise.all([
        fetchJson(base + '/chain/height'),
        fetchJson(base + '/queue-status'),
        fetchJson(base + '/admin/status'),
        fetchJson(base + '/admin/peers'),
    ]);
    return {
        reachable: Boolean(height || queue),
        element: height ? height.element : null,
        height: height ? height.height : null,
        head: height ? height.head_sha256 : null,
        protocol: (height && height.protocol) || (status && status.protocol) || null,
        version: (height && height.version) || (status && status.version) || null,
        pending: queue ? queue.pending : null,
        active: queue ? queue.active : null,
        verifying: queue ? queue.verifying : null,
        completed: queue ? queue.completed : null,
        failed: queue ? queue.failed : null,
        workers: status ? (status.workers || []).length : null,
        workersList: status ? (status.workers || []) : [],
        warnings: status ? (status.warnings || []) : [],
        paused: status ? status.paused : null,
        reward: status ? (status.reward_address || null) : null,
        peers: peers ? (peers.peers || []) : [],
    };
}

function staleMasterHosts(now = Date.now()) {
    const hosts = new Set();
    for (const url of knownMasters.stale(knownMasters.load(), now)) {
        const h = masterCleanup.hostOf(url);
        if (h) hosts.add(h);
    }
    return hosts;
}

function filterAddresses(list, hosts) {
    if (!Array.isArray(list) || !hosts || !hosts.size) return list || [];
    return list.filter((u) => !hosts.has(masterCleanup.hostOf(u)));
}

/** Hosts still in the recent address book (loopback is always kept). */
function visibleMasterHosts(now = Date.now()) {
    const recent = knownMasters.evict(knownMasters.load(), now);
    return new Set(Object.keys(recent).map(masterCleanup.hostOf)
        .filter(Boolean));
}

function filterProcessAddresses(list, recentHosts) {
    if (!Array.isArray(list)) return [];
    return list.filter((u) => {
        const h = masterCleanup.hostOf(u);
        if (!h || knownMasters.isLocalHost(h)) return true;
        return recentHosts.has(h);
    });
}

async function onOverview(req, res) {
    try {
        const stale = staleMasterHosts();
        const recent = visibleMasterHosts();
        const all = procs.list().map((p) => Object.assign({}, p, {
            masters: filterProcessAddresses(p.masters, recent),
            peers: filterProcessAddresses(p.peers, recent),
        }));
        const masters = [];
        for (const rec of all.filter((r) => r.kind === 'master' && r.alive)) {
            try {
                const info = await masterInfo(rec);
                if (info) info.peers = filterAddresses(info.peers, stale);
                masters.push(Object.assign({}, rec, { info }));
            } catch (e) {
                masters.push(Object.assign({}, rec, { info: null }));
            }
        }
        const external = (await procs.discoverMasters(8000, 8010)).map((m) =>
            Object.assign({}, m, { peers: filterAddresses(m.peers, stale) }));
        res.json({
            ok: true,
            processes: all,
            masters,
            external,
            dirs: procs.knownResultsDirs(),
            root: procs.ROOT,
        });
    } catch (e) {
        bad(res, 500, String(e));
    }
}

/** Remove addresses from every saved list and tell the live local masters. */
async function forgetEverywhere(urls) {
    const list = (Array.isArray(urls) ? urls : [urls]).filter(Boolean);
    if (!list.length) return { changed: [] };
    const paths = global.paths || {};
    const root = paths.PROJECT_ROOT || procs.ROOT;
    const resultsRoot = paths.RESULTS_DIR || path.join(root, 'results');
    let res = { changed: [] };
    try {
        res = masterCleanup.forget(list, {
            root,
            resultsRoot,
            configPath: paths.CONFIG_PATH || path.join(root, 'src', 'config.json'),
            overlayPath: paths.CONFIG_OVERLAY_PATH
                || path.join(resultsRoot, 'config.local.json'),
        });
        if (res.changed && res.changed.length) {
            console.log('[network] forgot ' + list.join(', ')
                + ': ' + res.changed.join(', '));
        }
    } catch (e) {
        console.log('[network] settings cleanup failed:', String(e));
    }
    try { procs.forgetAddresses(list); } catch (e) { /* best effort */ }
    for (const rec of procs.list().filter((r) => r.kind === 'master' && r.alive)) {
        for (const url of list) {
            try {
                await postJson(
                    `http://127.0.0.1:${rec.port}/admin/peers?url=${encodeURIComponent(url)}`,
                    null, 'DELETE');
            } catch (e) { /* the master may be restarting */ }
        }
    }
    return res;
}

// ---------- Start/stop ----------

async function onMasterStart(req, res) {
    try {
        const body = req.body || {};
        // Refuse before any side effect: an element preset rewrites
        // src/config.json, which the live master is reading.
        const busy = procs.masterRunning();
        if (busy) return bad(res, 400, procs.masterBusyText(busy));
        let element = null;
        if (body.element) {
            element = presets.applyElementPreset(
                global.paths.CONFIG_PATH, String(body.element),
                global.paths.CONFIG_OVERLAY_PATH).name;
        }
        const rec = await procs.startMaster({
            port: body.port,
            dir: body.dir,
            rewardAddress: body.rewardAddress,
            peers: Array.isArray(body.peers) ? body.peers : [],
            name: body.name,
        });
        res.json({ ok: true, process: Object.assign({ element }, rec) });
    } catch (e) {
        bad(res, 400, e.message || String(e));
    }
}

async function onWorkerStart(req, res) {
    try {
        const body = req.body || {};
        const rec = await procs.startWorker({
            name: body.name,
            rewardAddress: body.rewardAddress,
            priority: body.priority,
            masters: Array.isArray(body.masters) ? body.masters : [],
            elementFilter: body.elementFilter,
        });
        res.json({ ok: true, process: rec });
    } catch (e) {
        bad(res, 400, e.message || String(e));
    }
}

// Change the element filter of the running worker: stop it, start it again
// with the same name, payout address and masters. The page asks for
// confirmation first (a task in progress is cancelled with the process).
async function onWorkerRestart(req, res) {
    try {
        const body = req.body || {};
        const id = String(body.id || '');
        if (!id) return bad(res, 400, 'process id required');
        const rec = await procs.restartWorker(id, {
            elementFilter: body.elementFilter,
        });
        res.json({ ok: true, process: rec });
    } catch (e) {
        bad(res, 400, e.message || String(e));
    }
}

function onWorkerReset(req, res) {
    try {
        const id = (req.body || {}).id;
        if (!id) return bad(res, 400, 'process id required');
        res.json(procs.resetWorker(id));
    } catch (e) {
        bad(res, 400, e.message || String(e));
    }
}

function onProcessStop(req, res) {
    try {
        const id = (req.body || {}).id;
        if (!id) return bad(res, 400, 'process id required');
        res.json({ ok: true, process: procs.stop(id) });
    } catch (e) {
        bad(res, 400, e.message || String(e));
    }
}

function onProcessLog(req, res) {
    try {
        const id = req.query.id;
        if (!id) return bad(res, 400, 'id required');
        const offset = parseInt(req.query.offset, 10);
        res.json(Object.assign({ ok: true }, procs.readLog(id, offset)));
    } catch (e) {
        bad(res, 404, e.message || String(e));
    }
}

function onCp2kLog(req, res) {
    // The Worker tab console: worker CP2K runs only - the master's
    // verification output lives under master_cp2k/ and has its own card
    // (onMasterCp2kLog). Without this the newer master run showed up in the
    // Worker tab as if it were the worker's calculation.
    try {
        const dir = req.query.dir || (global.paths && global.paths.RESULTS_DIR);
        const tail = Math.min(parseInt(req.query.tail, 10) || 64 * 1024, 512 * 1024);
        res.json(Object.assign({ ok: true },
            procs.latestCp2kLog(dir, tail, { exclude: ['master_cp2k'] })));
    } catch (e) {
        bad(res, 404, e.message || String(e));
    }
}

function onMasterCp2kLog(req, res) {
    // The Master tab console: only the master's own verification output
    // (results/<element>/master_cp2k/*.out), never a worker run mixed in.
    try {
        const dir = req.query.dir || (global.paths && global.paths.RESULTS_DIR);
        const tail = Math.min(parseInt(req.query.tail, 10) || 64 * 1024, 512 * 1024);
        res.json(Object.assign({ ok: true },
            procs.latestCp2kLog(dir, tail, { subdir: 'master_cp2k' })));
    } catch (e) {
        bad(res, 404, e.message || String(e));
    }
}

// ---------- Master network ----------

async function onForks(req, res) {
    // Advanced diagnostics: competing branches as headers only. The master
    // never serves an unverified branch as chain data.
    try {
        const port = parseInt(req.query.port, 10) || 8000;
        const data = await fetchJson(`http://127.0.0.1:${port}/chain/forks`);
        if (!data) return bad(res, 502, `master on port ${port} did not answer`);
        res.json(data);
    } catch (e) {
        bad(res, 500, String(e));
    }
}

/** Peer URLs from the master's own config.json: a seed that needs no master. */
function configuredPeers() {
    try {
        const raw = cfgOverlay.loadConfigDoc(
            global.paths.CONFIG_PATH, global.paths.CONFIG_OVERLAY_PATH);
        const entry = raw.peers;
        const value = (entry && typeof entry === 'object' && 'value' in entry)
            ? entry.value : entry;
        return Array.isArray(value)
            ? value.map((u) => String(u).trim()).filter(Boolean) : [];
    } catch (e) {
        return [];
    }
}

/** Peer URLs saved by the master (peers.json): tracked even without a master. */
function storedPeerUrls() {
    try {
        const dir = (global.paths && global.paths.RESULTS_DIR)
            || path.join(procs.ROOT, 'results');
        const data = JSON.parse(fs.readFileSync(path.join(dir, 'peers.json'), 'utf8'));
        return Array.isArray(data)
            ? data.map((u) => String(u).trim()).filter(Boolean) : [];
    } catch (e) {
        return [];
    }
}

async function onNetwork(req, res) {
    try {
        const found = new Map();      // url -> entry
        const peerLists = new Map();  // master url -> its peer list (for gossip)

        // 1. The panel's own masters and roles started outside it.
        for (const rec of procs.list().filter((r) => r.kind === 'master' && r.alive)) {
            const url = `http://127.0.0.1:${rec.port}`;
            const info = await masterInfo(rec);
            found.set(url, {
                url, source: 'this panel', ok: info.reachable,
                height: info.height, peers: (info.peers || []).length,
                version: info.version || null,
                protocol: info.protocol || null,
                pid: rec.pid, dir: rec.dir,
            });
            peerLists.set(url, (info.peers || []).map(normaliseUrl));
        }
        for (const ext of await procs.discoverMasters(8000, 8010)) {
            if (found.has(ext.url)) continue;
            found.set(ext.url, {
                url: ext.url, source: 'outside the panel', ok: true,
                height: ext.height, peers: (ext.peers || []).length,
                version: ext.version || null, protocol: ext.protocol || null,
            });
            peerLists.set(ext.url, (ext.peers || []).map(normaliseUrl));
        }

        // 2. Seeds that do not need a LOCAL master: the operator's peer list
        // from config.json and the address book of remembered masters. The
        // wallet (and the worker list) must keep working when the master on
        // this host is down - one reachable master anywhere is enough.
        for (const [url, source] of [
            ...configuredPeers().map((u) => [u, 'config.json']),
            ...storedPeerUrls().map((u) => [u, 'peers.json']),
        ]) {
            const clean = normaliseUrl(url);
            if (clean && !found.has(clean)) {
                found.set(clean, {
                    url: clean, source, ok: false,
                    height: null, peers: 0,
                });
            }
        }
        for (const [url, rec] of Object.entries(knownMasters.load())) {
            const clean = normaliseUrl(url);
            if (!clean || found.has(clean)) continue;
            found.set(clean, {
                url: clean, source: rec.source || 'remembered', ok: false,
                height: rec.height, peers: 0, remembered: true,
            });
        }

        // 3. Public address exchange: /peers (its config) and /get_masters
        // (alive ones) need no admin token, so ANY reachable master grows the
        // graph; /admin/peers answers only the local ones.
        for (const url of [...found.keys()].slice(0, 12)) {
            const [own, alive] = await Promise.all([
                fetchJson(url + '/peers'),
                fetchJson(url + '/get_masters?limit=16'),
            ]);
            for (const info of [own, alive]) {
                for (const peer of (info && info.peers) || []) {
                    const clean = normaliseUrl(peer);
                    if (!clean) continue;
                    if (!peerLists.has(url)) peerLists.set(url, []);
                    const list = peerLists.get(url);
                    if (!list.includes(clean)) list.push(clean);
                    if (!found.has(clean)) {
                        found.set(clean, {
                            url: clean, source: 'master peer', ok: false,
                            height: null, peers: 0,
                        });
                    }
                }
            }
        }

        // 4. Probe what has not answered yet (a height is also the liveness
        // check), capped so a big address book cannot turn one refresh into a
        // hundred slow requests.
        let probes = 0;
        for (const entry of found.values()) {
            if (entry.ok || probes >= 24) continue;
            probes += 1;
            const h = await fetchJson(entry.url + '/chain/height');
            if (h) {
                entry.ok = true;
                entry.height = h.height;
                entry.version = h.version || entry.version || null;
                entry.protocol = h.protocol || entry.protocol || null;
            }
        }

        // 5. The address book: refresh what answered, keep the rest and
        // count the first failure of an unreachable address. An address that
        // has been unreachable for two days is forgotten everywhere and is
        // not returned to the panel or gossiped any more.
        const nowMs = Date.now();
        const before = knownMasters.load();
        const states = {};
        for (const [url, entry] of found) {
            states[url] = { ok: Boolean(entry.ok), height: entry.height,
                source: entry.source };
        }
        const book = knownMasters.merge(before, states, nowMs);
        const staleUrls = knownMasters.stale(before, nowMs)
            .filter((url) => !Object.prototype.hasOwnProperty.call(book, url));
        for (const [url, rec] of Object.entries(book)) {
            if (found.has(url)) continue;
            found.set(url, {
                url, source: rec.source || 'remembered', ok: false,
                height: rec.height, peers: 0, remembered: true,
            });
        }
        try {
            knownMasters.save(book);
        } catch (e) {
            console.log('[network] could not write the address book:', String(e));
        }
        try {
            const keepHosts = new Set([...Object.keys(book), ...found.keys()]
                .map(masterCleanup.hostOf).filter(Boolean));
            const paths = global.paths || {};
            const root = paths.PROJECT_ROOT || procs.ROOT;
            const resultsRoot = paths.RESULTS_DIR || path.join(root, 'results');
            const pruned = masterCleanup.pruneOrphanPins(
                { root, resultsRoot }, keepHosts);
            if (pruned.length) {
                console.log('[network] pruned orphan trust pins: '
                    + pruned.join(', '));
            }
        } catch (e) { /* orphan pins are cosmetic; never break /api/network */ }
        if (staleUrls.length) {
            await forgetEverywhere(staleUrls);
            const goneHosts = new Set(staleUrls.map(masterCleanup.hostOf)
                .filter(Boolean));
            for (const [url, entry] of [...found.entries()]) {
                if (!entry.ok && goneHosts.has(masterCleanup.hostOf(url))) {
                    found.delete(url);
                }
            }
            for (const [masterUrl, list] of peerLists.entries()) {
                peerLists.set(masterUrl,
                    filterAddresses(list, goneHosts));
            }
        }

        // 6. Gossip (local masters only: adding a peer needs the admin token,
        // which a remote master never gives to the panel).
        const gossip = [];
        if (Date.now() - _lastGossip > 30000) {
            _lastGossip = Date.now();
            const all = [...found.keys()];
            for (const [masterUrl, known] of peerLists) {
                const knownSet = new Set(known);
                const candidate = all.find((u) => u !== masterUrl && !knownSet.has(u));
                if (!candidate) continue;
                const r = await postJson(masterUrl + '/admin/peers', { url: candidate });
                if (r.status === 200) gossip.push({ master: masterUrl, peer: candidate });
            }
        }

        res.json({ ok: true, nodes: [...found.values()], gossip });
    } catch (e) {
        bad(res, 500, String(e));
    }
}


function normalMasterUrl(raw) {
    let s = String(raw || '').trim();
    if (!s) return '';
    if (!/^[a-z][a-z0-9+.-]*:\/\//i.test(s)) s = 'http://' + s;
    let u;
    try { u = new URL(s); } catch (e) { return ''; }
    if (u.protocol !== 'http:' && u.protocol !== 'https:') return '';
    if (!u.hostname || u.username || u.password) return '';
    return `${u.protocol}//${u.host}`;
}

// The Worker tab's manual address used to live only in the page JS: it never
// reached panel_masters.json, the local master or the worker (a running worker
// was started with the old --master list). Save it in the address book and
// propose it to the local masters now; /api/network keeps it visible and the
// worker learns it via the master's /get_masters on its next refresh.
async function onNetworkAdd(req, res) {
    try {
        const url = normalMasterUrl((req.body || {}).url);
        if (!url) {
            return bad(res, 400, 'a master address like host:port is required');
        }
        knownMasters.save(knownMasters.remember(knownMasters.load(), url, 'manual'));
        const pushed = [];
        for (const rec of procs.list().filter((r) => r.kind === 'master' && r.alive)) {
            const r = await postJson(`http://127.0.0.1:${rec.port}/admin/peers`,
                                     { url }, 'POST');
            pushed.push({ port: rec.port, status: r.status });
        }
        res.json({ ok: true, url, pushed });
    } catch (e) {
        bad(res, 500, String(e));
    }
}

async function onNetworkForget(req, res) {
    try {
        const url = normaliseUrl((req.body || {}).url);
        if (!url) return bad(res, 400, 'url required');
        knownMasters.save(knownMasters.forget(knownMasters.load(), url));
        await forgetEverywhere([url]);
        res.json({ ok: true });
    } catch (e) {
        bad(res, 500, String(e));
    }
}

async function onMasterTrust(req, res) {
    // Pinned peer node keys (master_trust.json) for the card's Re-pin list.
    try {
        const port = parseInt(req.query.port, 10);
        if (!port) return bad(res, 400, 'master port required');
        // postJson is a raw HTTP request with a status: fetchJson would hide
        // the difference between a dead master and an old build without the
        // /admin/trust route (a 404 after an update without a restart).
        const r = await postJson(`http://127.0.0.1:${port}/admin/trust`,
            null, 'GET', 4000);
        if (r.status === 0) {
            return bad(res, 502, `master on port ${port} did not answer`);
        }
        let data = null;
        try { data = JSON.parse(r.body); } catch (e) { data = null; }
        if (r.status === 200 && data) {
            const stale = staleMasterHosts();
            if (Array.isArray(data.pins) && stale.size) {
                data.pins = data.pins.filter(
                    (pin) => !stale.has(masterCleanup.hostOf(pin.url)));
            }
            return res.json(Object.assign({ ok: true }, data));
        }
        if (r.status === 404) {
            return bad(res, 502, `master on port ${port} has no /admin/trust`
                + ' (restart the master after an update?)');
        }
        return bad(res, 502,
            `master on port ${port} answered ${r.status}: ${String(r.body).slice(0, 200)}`);
    } catch (e) {
        bad(res, 500, String(e));
    }
}

async function onMasterNodeKeys(req, res) {
    // Transport X25519/Ed25519 keys of the local master, for the exchange.
    try {
        const port = parseInt(req.query.port, 10) || 8000;
        const r = await postJson(`http://127.0.0.1:${port}/admin/node-keys`,
            null, 'GET', 4000);
        if (r.status === 0) {
            return bad(res, 502, `master on port ${port} did not answer`);
        }
        let data = null;
        try { data = JSON.parse(r.body); } catch (e) { data = null; }
        if (r.status === 200 && data) {
            return res.json(Object.assign({ ok: true }, data));
        }
        return bad(res, 502,
            `master on port ${port} answered ${r.status}: ${String(r.body).slice(0, 200)}`);
    } catch (e) {
        bad(res, 500, String(e));
    }
}

const SECURE_CLIENTS_KEY = 'secure_clients';

function secureClientsStatic() {
    // Master stopped (or an old build): what the next start will load.
    const merged = cfgOverlay.loadConfigDoc(
        global.paths.CONFIG_PATH, global.paths.CONFIG_OVERLAY_PATH);
    const local = secureClients.normalizeList(
        merged && merged.secure_clients !== undefined
            ? cfgOverlay.entryValue(merged.secure_clients) : []);
    return { ok: true, live: false, keys: local, local, env: [] };
}

function saveSecureClientsOverlay(keys) {
    const overlay = cfgOverlay.readJson(global.paths.CONFIG_OVERLAY_PATH) || {};
    if (keys.length) overlay[SECURE_CLIENTS_KEY] = keys;
    else delete overlay[SECURE_CLIENTS_KEY];
    cfgOverlay.writeOverlay(global.paths.CONFIG_OVERLAY_PATH, overlay,
        global.paths.RESULTS_DIR);
}

function secureClientsView(data, live) {
    const local = secureClients.normalizeList(data.local || []);
    const env = secureClients.normalizeList(data.env || []);
    const keys = secureClients.normalizeList(data.keys || local.concat(env));
    return { ok: true, live, keys, local, env };
}

async function onMasterSecureClients(req, res) {
    // List trusted client keys: the running master's live list, or the
    // overlay/config that the next start will load when it does not answer.
    try {
        const port = parseInt(req.query.port, 10) || 8000;
        const r = await postJson(
            `http://127.0.0.1:${port}/admin/secure-clients`, null, 'GET', 4000);
        if (r.status === 200) {
            let data = null;
            try { data = JSON.parse(r.body); } catch (e) { data = null; }
            if (data && data.ok) return res.json(secureClientsView(data, true));
        }
        if (r.status === 0 || r.status === 404) {
            return res.json(secureClientsStatic());
        }
        return bad(res, 502,
            `master on port ${port} answered ${r.status}: ${String(r.body).slice(0, 200)}`);
    } catch (e) {
        bad(res, 500, String(e));
    }
}

async function onMasterSecureClientAdd(req, res) {
    // Validate, then apply live (running master) or save the overlay (stopped).
    try {
        const body = req.body || {};
        const port = parseInt(body.port, 10) || 8000;
        const r = await postJson(`http://127.0.0.1:${port}/admin/secure-clients`,
            { key: String(body.key || '') }, 'POST', 5000);
        if (r.status === 200) {
            let data = null;
            try { data = JSON.parse(r.body); } catch (e) { data = null; }
            if (data && data.ok) {
                const view = secureClientsView(data, true);
                console.log('[trust] secure_clients += '
                    + String(view.local[view.local.length - 1] || '').slice(0, 16)
                    + '... (master :' + port + ', live)');
                return res.json(view);
            }
        }
        if (r.status === 400 || r.status === 409) {
            return bad(res, r.status, secureClients.detailText(
                r.body, 'master refused the key'));
        }
        if (r.status === 404) {
            return bad(res, 502, `master on port ${port} has no `
                + '/admin/secure-clients (restart the master after an update?)');
        }
        if (r.status !== 0) {
            return bad(res, 502, `master on port ${port} answered ${r.status}: `
                + String(r.body).slice(0, 200));
        }
        // No answer at all: only a stopped master may be edited statically.
        const busy = procs.masterRunning();
        if (busy) {
            return bad(res, 502, `master on port ${port} did not answer `
                + `(pid ${busy.pid} is running); try again or restart it`);
        }
        const current = secureClientsStatic();
        const added = secureClients.addToList(current.local, body.key);
        if (!added.ok) return bad(res, added.code, added.error);
        saveSecureClientsOverlay(added.keys);
        console.log('[trust] secure_clients += ' + added.key.slice(0, 16)
            + '... (saved to config.local.json)');
        const env = secureClients.normalizeList(current.env);
        return res.json({ ok: true, live: false, keys: added.keys, local: added.keys, env });
    } catch (e) {
        bad(res, 500, String(e));
    }
}

async function onMasterSecureClientRemove(req, res) {
    // Revoke a trusted client key: live master or overlay when it is stopped.
    try {
        const body = req.body || {};
        const key = secureClients.validKey(body.key);
        if (!key) {
            return bad(res, 400, 'a public key must be exactly 64 hex '
                + 'characters (0-9, a-f)');
        }
        const port = parseInt(body.port, 10) || 8000;
        const r = await postJson(
            `http://127.0.0.1:${port}/admin/secure-clients?key=${encodeURIComponent(key)}`,
            null, 'DELETE', 5000);
        if (r.status === 200) {
            let data = null;
            try { data = JSON.parse(r.body); } catch (e) { data = null; }
            if (data && data.ok) {
                console.log('[trust] secure_clients -= ' + key.slice(0, 16)
                    + '... (master :' + port + ', live)');
                return res.json(secureClientsView(data, true));
            }
        }
        if (r.status === 400 || r.status === 409) {
            return bad(res, r.status, secureClients.detailText(
                r.body, 'master refused to remove the key'));
        }
        if (r.status === 404) {
            const text = secureClients.detailText(r.body, '');
            if (/not in the trusted list/i.test(text)) {
                return bad(res, 404, text);
            }
            return bad(res, 502, `master on port ${port} has no `
                + '/admin/secure-clients (restart the master after an update?)');
        }
        if (r.status !== 0) {
            return bad(res, 502, `master on port ${port} answered ${r.status}: `
                + String(r.body).slice(0, 200));
        }
        const busy = procs.masterRunning();
        if (busy) {
            return bad(res, 502, `master on port ${port} did not answer `
                + `(pid ${busy.pid} is running); try again or restart it`);
        }
        const current = secureClientsStatic();
        const removed = secureClients.removeFromList(current.local, key);
        if (!removed.ok) return bad(res, removed.code, removed.error);
        saveSecureClientsOverlay(removed.keys);
        console.log('[trust] secure_clients -= ' + key.slice(0, 16)
            + '... (removed from config.local.json)');
        return res.json({ ok: true, live: false, keys: removed.keys,
                          local: removed.keys, env: [] });
    } catch (e) {
        bad(res, 500, String(e));
    }
}

async function onMasterPeers(req, res) {
    try {
        const body = req.body || {};
        const port = parseInt(body.port, 10);
        if (!port) return bad(res, 400, 'master port required');
        if (!body.url) return bad(res, 400, 'peer url required');

        const peer = String(body.url).trim();
        if (body.action === 'rekey') {
            // TOFU re-pin: an explicit confirm replaces the pinned key with the
            // one from the peer's signed /secure/hello (the panel showed both).
            const r = await postJson(
                `http://127.0.0.1:${port}/admin/trust/rekey`,
                { url: peer, confirm: Boolean(body.confirm) }, 'POST', 12000);
            let out = null;
            try { out = JSON.parse(r.body); } catch (e) { out = null; }
            if (r.status === 200 && out) return res.json(out);
            const detail = out && out.detail;
            return bad(res, r.status || 502,
                detail && detail.message ? detail.message
                    : `master answered ${r.status}: ${String(r.body).slice(0, 200)}`);
        }
        const base = `http://127.0.0.1:${port}/admin/peers`;
        // The master's DELETE reads the peer as a QUERY parameter
        // (`admin_peer_del(url: str)`): a JSON body is a 422 "query.url Field
        // required". The POST takes a body, so the two differ on purpose.
        const text = body.action === 'del'
            ? await postJson(`${base}?url=${encodeURIComponent(peer)}`, null, 'DELETE')
            : await postJson(base, { url: peer }, 'POST');
        let body2 = null;
        try { body2 = JSON.parse(text.body); } catch (e) { body2 = null; }
        if (text.status === 200 && body2) return res.json({ ok: true, peers: body2.peers });
        if (text.status === 404 && body.action === 'del') {
            return res.json({ ok: true, peers: null, note: 'peer already removed' });
        }
        if (text.status === 409 && body2 && body2.detail
            && body2.detail.code === 'peer_key_changed') {
            // The master's TOFU pin refuses the address because the peer was
            // rebuilt: hand the old/new keys to the page so the operator can
            // confirm the new key instead of editing the trust file by hand.
            return res.status(409).json({
                ok: false,
                code: 'peer_key_changed',
                url: body2.detail.url || peer,
                old: body2.detail.old || '',
                new: body2.detail.new || '',
                error: body2.detail.message || 'the peer node key has changed',
            });
        }
        const detail = body2 && body2.detail;
        return bad(res, 502, `master answered ${text.status}: ${
            typeof detail === 'string' ? detail : text.body.slice(0, 200)}`);
    } catch (e) {
        bad(res, 500, String(e));
    }
}

// ---------- Worker trust (TOFU master keys) ----------

async function onWorkerTrust(req, res) {
    // The worker has no port: the panel asks its CLI to read the TOFU book.
    try {
        const out = await runPython(
            ['src/worker/worker-cli.py', 'trust', 'list'], {}, 15000);
        const stale = staleMasterHosts();
        if (out && Array.isArray(out.pins) && stale.size) {
            out.pins = out.pins.filter(
                (pin) => !stale.has(masterCleanup.hostOf(pin.url)));
        }
        res.json(out);
    } catch (e) {
        bad(res, 500, String(e));
    }
}

async function onWorkerTrustRekey(req, res) {
    // Plan (confirm false) or accept (confirm true) a rebuilt master's new key
    // in results/worker_trust.json. A running worker reloads the file.
    try {
        const body = req.body || {};
        const url = normalMasterUrl(body.url);
        if (!url) return bad(res, 400, 'master url required');
        const args = ['src/worker/worker-cli.py', 'trust', 'rekey',
            '--url', url];
        if (body.confirm) args.push('--confirm');
        const out = await runPython(args, {}, 20000);
        res.json(out);
    } catch (e) {
        bad(res, 500, String(e));
    }
}

// ---------- Wallet ----------

function walletRoot(body) {
    // No explicit root: webwallet reads results_dir from src/wallet.json.
    const raw = body && body.resultsRoot;
    if (!raw) return null;
    const abs = path.resolve(String(raw));
    if (!isInsideRoot(abs)) throw new Error('the results directory must be inside the project');
    return abs;
}

function walletArgs(base, body) {
    const args = base.slice();
    const root = walletRoot(body);
    if (root) args.push('--results-root', root);
    return args;
}

function onWalletConfirmations(req, res) {
    // Wallet policy, not a master setting: how many blocks must pass before a
    // coinbase output can be spent. Consensus maturity is COINBASE_MATURITY = 30;
    // this only decides what the wallet and the master's mempool offer.
    try {
        const body = req.body || {};
        const value = Number(body.value);
        if (!Number.isInteger(value) || value < 0) {
            return bad(res, 400, 'confirmations must be a non-negative integer');
        }
        const target = global.paths.WALLET_CONFIG_PATH;
        let current = _readJsonFile(target, {});
        if (!current || typeof current !== 'object' || Array.isArray(current)) {
            current = {};
        }
        current.confirmations = value;
        let owner = null;
        try { owner = fs.statSync(target); } catch (e) { owner = null; }
        const tmp = target + '.tmp';
        fs.writeFileSync(tmp, JSON.stringify(current, null, 2) + '\n', 'utf8');
        if (owner) {
            try { fs.chownSync(tmp, owner.uid, owner.gid); } catch (e) { /* no permission - skip */ }
        }
        fs.renameSync(tmp, target);
        res.json({ ok: true, value });
    } catch (e) {
        bad(res, 500, String(e));
    }
}

async function onWalletInfo(req, res) {
    try {
        const body = req.body || {};
        if (!body.password) return bad(res, 400, 'wallet password required');
        const args = walletArgs(['src/wallet/webwallet.py', 'info'], body);
        if (body.name) args.push('--name', String(body.name));
        if (body.element) args.push('--element', String(body.element));
        for (const url of (body.masters || [])) {
            if (url) args.push('--master', String(url));
        }
        const out = await runPython(
            args,
            { WEBUI_WALLET_PASSWORD: String(body.password) }, 90000);
        res.json(out);
    } catch (e) {
        bad(res, 500, String(e));
    }
}

async function onWalletList(req, res) {
    // Which wallets exist at all: names only, no secrets.
    try {
        const body = req.body || {};
        const out = await runPython(
            walletArgs(['src/wallet/webwallet.py', 'list'], body), {}, 20000);
        res.json(out);
    } catch (e) {
        bad(res, 500, String(e));
    }
}

async function onWalletCreate(req, res) {
    // Explicit creation: name + password. Nothing is created on its own.
    try {
        const body = req.body || {};
        const name = String(body.name || '').trim();
        if (!name) return bad(res, 400, 'wallet name required');
        if (!body.password) return bad(res, 400, 'wallet password required');
        const args = walletArgs(['src/wallet/webwallet.py', 'create'], body);
        args.push('--name', name);
        const out = await runPython(
            args, { WEBUI_WALLET_PASSWORD: String(body.password) }, 30000);
        res.json(out);
    } catch (e) {
        bad(res, 500, String(e));
    }
}

async function onWalletImport(req, res) {
    // Restore a wallet from a BIP39 recovery phrase (12/15/18/21/24 words).
    try {
        const body = req.body || {};
        const name = String(body.name || '').trim();
        const phrase = String(body.phrase || '').trim();
        if (!name) return bad(res, 400, 'wallet name required');
        if (!body.password) return bad(res, 400, 'wallet password required');
        if (!phrase) return bad(res, 400, 'recovery phrase required');
        const args = walletArgs(['src/wallet/webwallet.py', 'import'], body);
        args.push('--name', name);
        const count = parseInt(body.addresses, 10);
        if (Number.isFinite(count) && count > 0) {
            args.push('--addresses', String(count));
        }
        const out = await runPython(args, {
            WEBUI_WALLET_PASSWORD: String(body.password),
            WEBUI_WALLET_PHRASE: phrase,
        }, 30000);
        res.json(out);
    } catch (e) {
        bad(res, 500, String(e));
    }
}

async function onWalletRecovery(req, res) {
    // Show the 24-word backup phrase of an opened wallet (needs its password).
    try {
        const body = req.body || {};
        const name = String(body.name || '').trim();
        if (!body.password) return bad(res, 400, 'wallet password required');
        if (!name) return bad(res, 400, 'wallet name required');
        const args = walletArgs(['src/wallet/webwallet.py', 'recovery'], body);
        args.push('--name', name);
        const out = await runPython(
            args, { WEBUI_WALLET_PASSWORD: String(body.password) }, 30000);
        res.json(out);
    } catch (e) {
        bad(res, 500, String(e));
    }
}

async function onWalletChains(req, res) {
    // Which elements (systems) exist in this results directory: each has its own
    // chain - in the wallet that is like different metals.
    try {
        const body = req.body || {};
        const out = await runPython(
            walletArgs(['src/wallet/webwallet.py', 'chains'], body), {}, 20000);
        res.json(out);
    } catch (e) {
        bad(res, 500, String(e));
    }
}

async function onWalletSend(req, res) {
    try {
        const body = req.body || {};
        if (!body.password) return bad(res, 400, 'wallet password required');
        // Amounts are entered in DFT ("12.5") and parsed strictly: no float,
        // at most 6 digits. The same string goes to webwallet - it parses it into
        // integer base units (consensus is integer).
        const amountText = String(body.amount === undefined || body.amount === null
            ? '' : body.amount).trim();
        const amountUnits = Money.parse(amountText);
        if (amountUnits === null || amountUnits <= 0) {
            return bad(res, 400, `amount in ${Money.TICKER}, for example 12.5`);
        }
        let feeText = '';
        if (body.fee !== undefined && body.fee !== null && body.fee !== '') {
            feeText = String(body.fee).trim();
            const feeUnits = Money.parse(feeText);
            if (feeUnits === null || feeUnits < 0) {
                return bad(res, 400, `fee in ${Money.TICKER}, for example 0.1`);
            }
        }

        const args = walletArgs(['src/wallet/webwallet.py', 'send'], body);
        args.push('--to', String(body.to || ''), '--amount', amountText);
        if (body.policy) args.push('--policy', JSON.stringify(body.policy));
        if (body.preimage) args.push('--preimage', String(body.preimage));
        if (Array.isArray(body.spend) && body.spend.length)
            args.push('--spend', body.spend.map(String).join(','));
        if (feeText) args.push('--fee', feeText);
        if (body.name) args.push('--name', String(body.name));
        if (body.element) args.push('--element', String(body.element));
        const masters = (body.masters || []).map((m) => String(m).trim()).filter(Boolean);
        for (const url of masters) args.push('--master', url);

        const out = await runPython(args, { WEBUI_WALLET_PASSWORD: String(body.password) }, 90000);
        res.json(out);
    } catch (e) {
        bad(res, 500, String(e));
    }
}

async function onWalletNewKey(req, res) {
    try {
        const body = req.body || {};
        if (!body.password) return bad(res, 400, 'wallet password required');
        const args = walletArgs(['src/wallet/webwallet.py', 'newkey'], body);
        if (body.name) args.push('--name', String(body.name));
        if (body.element) args.push('--element', String(body.element));
        const out = await runPython(
            args, { WEBUI_WALLET_PASSWORD: String(body.password) }, 30000);
        res.json(out);
    } catch (e) {
        bad(res, 500, String(e));
    }
}

async function onWalletPasswd(req, res) {
    try {
        const body = req.body || {};
        if (!body.password || !body.newPassword) {
            return bad(res, 400, 'old and new passwords required');
        }
        const args = walletArgs(['src/wallet/webwallet.py', 'passwd'], body);
        args.push('--change-to', String(body.newPassword));
        if (body.name) args.push('--name', String(body.name));
        if (body.element) args.push('--element', String(body.element));
        const out = await runPython(args, { WEBUI_WALLET_PASSWORD: String(body.password) }, 30000);
        res.json(out);
    } catch (e) {
        bad(res, 500, String(e));
    }
}

async function onWalletTx(req, res) {
    try {
        const body = req.body || {};
        if (!body.txid) return bad(res, 400, 'txid required');
        const args = walletArgs(['src/wallet/webwallet.py', 'tx'], body);
        args.push('--txid', String(body.txid));
        if (body.element) args.push('--element', String(body.element));
        for (const url of (body.masters || [])) {
            if (url) args.push('--master', String(url));
        }
        const out = await runPython(args, {}, 20000);
        res.json(out);
    } catch (e) {
        bad(res, 500, String(e));
    }
}

// ---------- Block explorer ----------

const explorerJobs = new Map();

function explorerSafeName(element) {
    return String(element || 'all').replace(/[^A-Za-z0-9_.+-]/g, '_')
        .slice(0, 64) || 'all';
}

function explorerProgressPath(element) {
    return path.join(os.tmpdir(),
        `cp2k-explorer-${explorerSafeName(element)}.json`);
}

// Fast master list for the background refresh: configured peers, the
// address book and running local masters. /api/network does many live
// probes (dead masters time out); the explorer must not wait for it.
function explorerKnownMasters() {
    const out = [];
    const add = (u) => {
        const c = normaliseUrl(u);
        if (c && out.indexOf(c) < 0) out.push(c);
    };
    try {
        for (const rec of procs.list()
            .filter((r) => r.kind === 'master' && r.alive)) {
            add(`http://127.0.0.1:${rec.port}`);
        }
    } catch (e) { /* best effort */ }
    try { for (const u of configuredPeers()) add(u); } catch (e) { /* */ }
    try { for (const u of storedPeerUrls()) add(u); } catch (e) { /* */ }
    try {
        for (const url of Object.keys(knownMasters.load() || {})) add(url);
    } catch (e) { /* best effort */ }
    return out.slice(0, 32);
}

function explorerWriteProgress(file, data) {
    try {
        fs.writeFileSync(file, JSON.stringify(data));
    } catch (e) { /* best effort progress */ }
}

// Start a background refresh of the explorer's independent chain view.
// The Python process writes its phase/progress to a JSON file; the UI
// polls /api/explorer/refresh while showing the last snapshot.
async function onExplorerRefreshStart(req, res) {
    try {
        const body = req.body || {};
        const query = req.query || {};
        const element = String(body.element || query.element || '').trim();
        if (!element) return bad(res, 400, 'element required');
        const sent = explorerMasterList(req);
        const masters = sent.length ? sent : explorerKnownMasters();
        if (!masters.length) {
            return res.json({ ok: false, code: 'no_masters',
                error: 'no masters known' });
        }
        const existing = explorerJobs.get(element);
        if (existing && existing.child && existing.child.exitCode === null) {
            return res.json({ ok: true, element, started: true,
                already: true });
        }
        const progressPath = explorerProgressPath(element);
        explorerWriteProgress(progressPath, {
            phase: 'connecting', element, target: null, have: null,
            done: 0, total: 0, percent: 0, ts: Date.now() / 1000,
        });
        const args = ['src/explorer/explorer.py', 'refresh',
            '--results-root', global.paths.RESULTS_DIR,
            '--element', element, '--progress', progressPath];
        for (const url of masters) args.push('--master', url);
        const child = spawn('python3', args, {
            cwd: procs.ROOT,
            env: Object.assign({}, process.env),
            stdio: 'ignore',
        });
        const rec = { child, progressPath, startedAt: Date.now() };
        explorerJobs.set(element, rec);
        child.on('error', (err) => {
            if (explorerJobs.get(element) === rec) explorerJobs.delete(element);
            explorerWriteProgress(progressPath, {
                phase: 'error', element, percent: 0,
                error: String((err && err.message) || err),
                ts: Date.now() / 1000,
            });
        });
        child.on('exit', (code) => {
            if (explorerJobs.get(element) === rec) explorerJobs.delete(element);
            if (code === 0) return;
            let last = null;
            try {
                last = JSON.parse(fs.readFileSync(progressPath, 'utf8'));
            } catch (e) { last = null; }
            if (!last || (last.phase !== 'done' && last.phase !== 'error')) {
                explorerWriteProgress(progressPath, {
                    phase: 'error', element, percent: 0,
                    error: `refresh failed (exit code ${code})`,
                    ts: Date.now() / 1000,
                });
            }
        });
        res.json({ ok: true, element, started: true });
    } catch (e) {
        bad(res, 500, String(e));
    }
}

async function onExplorerRefreshStatus(req, res) {
    try {
        const body = req.body || {};
        const query = req.query || {};
        const element = String(body.element || query.element || '').trim();
        if (!element) return bad(res, 400, 'element required');
        const progressPath = explorerProgressPath(element);
        let data = null;
        try {
            data = JSON.parse(fs.readFileSync(progressPath, 'utf8'));
        } catch (e) { data = null; }
        if (!data || typeof data !== 'object') {
            data = { phase: 'idle', element, target: null, percent: 0 };
        }
        const rec = explorerJobs.get(element);
        const active = Boolean(rec && rec.child && rec.child.exitCode === null);
        res.json(Object.assign({ ok: true, active }, data, { element }));
    } catch (e) {
        bad(res, 500, String(e));
    }
}

// Master URLs the explorer may use for its own chain view (same list as
// the Wallet tab). They arrive in the POST body or the query string.
function explorerMasterList(req) {
    const body = (req && req.body) || {};
    const query = (req && req.query) || {};
    let raw = body.masters !== undefined ? body.masters : query.masters;
    if (typeof raw === 'string') {
        try { raw = JSON.parse(raw); } catch (e) { raw = raw.split(','); }
    }
    if (!Array.isArray(raw)) return [];
    const out = [];
    for (const url of raw.slice(0, 32)) {
        const u = String(url || '').trim();
        if (u) out.push(u);
    }
    return out;
}

// Chains (elements) available in the results directory, with heights.
async function onExplorerChains(req, res) {
    try {
        const args = ['src/explorer/explorer.py', 'chains',
            '--results-root', global.paths.RESULTS_DIR];
        for (const url of explorerMasterList(req)) {
            args.push('--master', url);
        }
        const out = await runPython(args, {}, 60000);
        res.json(out);
    } catch (e) {
        bad(res, 500, String(e));
    }
}

// Newest blocks of the selected chain: the start table under the search bar.
async function onExplorerRecent(req, res) {
    try {
        const body = req.body || {};
        const query = req.query || {};
        let limit = parseInt(body.limit || query.limit || 10, 10);
        if (!Number.isFinite(limit)) limit = 10;
        limit = Math.max(1, Math.min(limit, 50));
        const args = ['src/explorer/explorer.py', 'recent',
            '--results-root', global.paths.RESULTS_DIR,
            '--limit', String(limit)];
        const element = String(body.element || query.element || '').trim();
        if (element) args.push('--element', element);
        // Masters may feed the wallet chain view (same list as the Wallet tab).
        for (const url of explorerMasterList(req)) {
            args.push('--master', url);
        }
        const out = await runPython(args, {}, 60000);
        res.json(out);
    } catch (e) {
        bad(res, 500, String(e));
    }
}

async function onExplorerSearch(req, res) {
    // Read-only lookup over the local chain files (SQLite index explorer.db):
    // transaction hash, block hash/number or wallet address of ONE chain.
    try {
        const body = req.body || {};
        const query = String((body && body.query)
            || (req.query && (req.query.q || req.query.query)) || '').trim();
        if (!query) return bad(res, 400, 'query required');
        if (query.length > 200) return bad(res, 400, 'query is too long');
        const element = String((body && body.element)
            || (req.query && req.query.element) || '').trim();
        const args = ['src/explorer/explorer.py', 'search',
            '--results-root', global.paths.RESULTS_DIR,
            '--query', query];
        if (element) args.push('--element', element);
        for (const url of explorerMasterList(req)) {
            args.push('--master', url);
        }
        const out = await runPython(args, {}, 60000);
        res.json(out);
    } catch (e) {
        bad(res, 500, String(e));
    }
}

// ---------- MACE ----------

function onMacePlan(req, res) {
    try {
        const query = req.query || {};
        res.json(procs.macePlan({ element: query.element, outputDir: query.dir }));
    } catch (e) {
        bad(res, 500, String(e));
    }
}

function onMaceRun(req, res) {
    try {
        const body = req.body || {};
        const rec = procs.startMace({
            element: body.element,
            resultsDir: body.resultsDir,
            outputDir: body.outputDir,
            model: body.model,
            finalDft: typeof body.finalDft === 'boolean' ? body.finalDft : undefined,
            skipTrain: Boolean(body.skipTrain),
            skipSearch: Boolean(body.skipSearch),
        });
        res.json({ ok: true, process: rec });
    } catch (e) {
        bad(res, 400, e.message || String(e));
    }
}

// Final CP2K progress table of the MACE tab: rows per size read from the
// pipeline checkpoint (state, current run, paused flag). Read-only.
function onMaceFinal(req, res) {
    try {
        const query = req.query || {};
        res.json(procs.maceFinal({ element: query.element, outputDir: query.dir }));
    } catch (e) {
        bad(res, 500, e.message || String(e));
    }
}

// Pause / resume the pipeline: the panel writes the flag file the pipeline
// and its CP2K child obey (SIGSTOP/SIGCONT, nothing is lost).
function onMacePause(req, res) {
    try {
        const body = req.body || {};
        res.json(procs.maceSetPause({
            element: body.element,
            outputDir: body.outputDir,
            paused: Boolean(body.paused),
        }));
    } catch (e) {
        bad(res, 400, e.message || String(e));
    }
}

// Retry failed final CP2K runs: a retry-only pipeline when idle, a queued
// request for the running pipeline otherwise. The retry runs the solver ladder.
function onMaceRetry(req, res) {
    try {
        const body = req.body || {};
        res.json(procs.maceRetry({
            element: body.element,
            outputDir: body.outputDir,
            n: body.n,
            sizes: body.sizes,
        }));
    } catch (e) {
        bad(res, 400, e.message || String(e));
    }
}

// The report lives in the MACE output directory, not in the panel: the tab
// asks whether it exists and opens it through the route below. The resolver in
// mace_report.js keeps the path inside the project and fixes the file name.
function onMaceReportInfo(req, res) {
    try {
        const dir = String((req.query && req.query.dir) || '').trim();
        const found = maceReport.resolveReport(global.paths.PROJECT_ROOT, dir);
        if (!found.ok || !found.exists) {
            return res.json({ ok: true, exists: false, error: found.error || '' });
        }
        res.json({
            ok: true, exists: true, url: maceReport.urlFor(dir),
            size: found.size, mtime: found.mtime,
        });
    } catch (e) {
        bad(res, 500, String(e));
    }
}

function onMaceReportPage(req, res) {
    let found;
    try {
        const dir = String((req.query && req.query.dir) || '').trim();
        found = maceReport.resolveReport(global.paths.PROJECT_ROOT, dir);
    } catch (e) {
        return res.status(500).type('html').send(
            '<!doctype html><meta charset="utf-8"><p>Report error.</p>');
    }
    if (!found.ok || !found.exists) {
        return res.status(404).type('html').send(
            '<!doctype html><meta charset="utf-8">'
            + '<p>No structures report yet. Run MACE first; the file appears in '
            + 'the output directory when the run finishes.</p>');
    }
    let html;
    try {
        html = fs.readFileSync(found.file, 'utf8');
    } catch (e) {
        return res.status(500).type('html').send(
            '<!doctype html><meta charset="utf-8"><p>Report is unreadable.</p>');
    }
    // The panel ships three.js (static_pages/vendor), so the report it serves
    // runs without the internet: the CDN URL in the import map is replaced with
    // the local one and the CSP drops unpkg. The file on disk keeps the CDN
    // import and stays usable on its own.
    const out = maceReport.rewriteThree(html, maceReport.localThree());
    res.setHeader('Content-Security-Policy', maceReport.cspFor(out.rewritten));
    res.setHeader('Cache-Control', 'no-store');
    res.type('html').send(out.html);
}

// ==================== legacy handlers ====================

function onGetElements(req, res) {
    // Element catalogue for drop-downs (master, MACE, wallet).
    // No secrets here: symbol, name, diameter, pseudopotential, valence.
    try {
        res.json({ ok: true, basis: presets.BASIS, elements: presets.ELEMENT_LIST });
    } catch (e) {
        bad(res, 500, String(e));
    }
}


function detectScheduler() {
    // The scheduler name lets the worker preset pick a launcher (srun) only
    // where a scheduler really exists; many cores alone is not SLURM.
    const env = process.env || {};
    if (String(env.SLURM_JOB_ID || '').trim()
        || String(env.SLURM_CLUSTER_NAME || '').trim()) return 'slurm';
    if (String(env.PBS_JOBID || '').trim()) return 'pbs';
    if (String(env.LSB_JOBID || '').trim()) return 'lsf';
    if (String(env.KUBERNETES_SERVICE_HOST || '').trim()) return 'kubernetes';
    return '';
}

function onHardware(req, res) {
    // The panel guesses the node class once: a scheduler environment or many
    // cores means a cluster, a visible NVIDIA device means a GPU machine.
    // The guess only pre-selects a preset; the operator can change it.
    try {
        // availableParallelism respects the CPU affinity mask (a Slurm
        // allocation, a cpuset) where os.cpus() shows the whole host.
        const cores = (typeof os.availableParallelism === 'function'
            ? os.availableParallelism() : (os.cpus() || []).length) || 1;
        const ramGb = Math.round(os.totalmem() / (1024 ** 3));
        const gpu = fs.existsSync('/dev/nvidia0')
            || fs.existsSync('/dev/nvidiactl')
            || Boolean(String(process.env.CUDA_VISIBLE_DEVICES || '').trim())
            || Boolean(String(process.env.NVIDIA_VISIBLE_DEVICES || '').trim());
        const scheduler = detectScheduler();
        const cluster = Boolean(scheduler) || cores >= 32;
        const preset = cluster ? 'cluster' : (gpu ? 'gpu' : 'desktop');
        res.json({ ok: true, preset, cores, ram_gb: ramGb, gpu, cluster,
                   scheduler });
    } catch (e) {
        bad(res, 500, String(e));
    }
}

function onGetConfig(req, res) {
    try {
        // Release defaults (src/config.json, tracked) + operator overlay
        // (results/config.local.json, ignored): the tracked file stays clean.
        const merged = cfgOverlay.loadConfigDoc(
            global.paths.CONFIG_PATH, global.paths.CONFIG_OVERLAY_PATH);
        res.json({ ok: true, config: merged });
    } catch (e) {
        bad(res, 500, String(e));
    }
}

function onSaveConfig(req, res) {
    try {
        const incoming = req.body && req.body.config;
        if (!incoming || typeof incoming !== 'object') return bad(res, 400, 'config must be an object');
        // Settings are closed while a master runs, in the API and not only in
        // the page: the live master holds the config in memory.
        const busy = procs.masterRunning();
        if (busy) return bad(res, 400, procs.masterBusyText(busy));

        const baseDoc = cfgOverlay.readJson(global.paths.CONFIG_PATH) || {};
        const existing = cfgOverlay.readJson(global.paths.CONFIG_OVERLAY_PATH) || {};
        const over = cfgOverlay.overlayFromConfigDoc(baseDoc, incoming, existing);
        cfgOverlay.writeOverlay(global.paths.CONFIG_OVERLAY_PATH, over,
            global.paths.RESULTS_DIR);
        const updated = cfgOverlay.mergeConfigDoc(baseDoc, over);
        // Keep the panel in sync even when the language was changed through
        // the API rather than the /lang/... link.
        const lang = updated.language && updated.language.value;
        if (['en', 'ru'].includes(String(lang))) {
            res.cookie('lang', String(lang), {
                httpOnly: true, sameSite: 'lax', maxAge: 365 * 24 * 3600 * 1000,
            });
        }
        res.json({ ok: true, config: updated });
    } catch (e) {
        bad(res, 500, String(e));
    }
}

function _readJsonFile(file, fallback) {
    try {
        return JSON.parse(fs.readFileSync(file, 'utf8'));
    } catch (e) {
        return fallback;
    }
}

function onGetWorkerConfig(req, res) {
    // Worker-local settings live in their own src/worker.json: the master's
    // config.json is never exposed here, so the two roles cannot overwrite
    // each other's parameters.
    try {
        const cfg = cfgOverlay.loadWorkerDoc(
            global.paths.WORKER_CONFIG_PATH, global.paths.WORKER_OVERLAY_PATH);
        res.json({ ok: true, config: cfg });
    } catch (e) {
        bad(res, 500, String(e));
    }
}

function onSaveWorkerConfig(req, res) {
    try {
        const incoming = req.body && req.body.config;
        if (!incoming || typeof incoming !== 'object') {
            return bad(res, 400, 'config must be an object');
        }
        const baseDoc = cfgOverlay.readJson(global.paths.WORKER_CONFIG_PATH) || {};
        const current = cfgOverlay.loadWorkerDoc(
            global.paths.WORKER_CONFIG_PATH, global.paths.WORKER_OVERLAY_PATH);
        const updated = Object.assign({}, current, incoming);
        // cp2k is a section: merge it too, so a form that sends one field
        // does not drop the rest of the section.
        updated.cp2k = Object.assign({}, current.cp2k || {}, incoming.cp2k || {});
        const over = cfgOverlay.overlayFromWorker(baseDoc, updated);
        cfgOverlay.writeOverlay(global.paths.WORKER_OVERLAY_PATH, over,
            global.paths.RESULTS_DIR);
        res.json({ ok: true, config: updated });
    } catch (e) {
        bad(res, 500, String(e));
    }
}

function onStatus(req, res) {
    const all = procs.list();
    res.json({ ok: true, processes: all });
}

// The verification strip of the panel: how much of a master's chain its
// own CP2K has checked. The master answers in chain order (one cell per slice
// of the chain), the drawing lives in static_pages/verifybar.js.
async function onVerified(req, res) {
    const port = parseInt(req.query.port, 10) || 8000;
    const cells = Math.max(1, Math.min(parseInt(req.query.cells, 10) || 160, 400));
    const data = await fetchJson(
        `http://127.0.0.1:${port}/admin/verified?cells=${cells}`);
    if (!data || typeof data !== 'object' || Array.isArray(data)) {
        return res.json({ ok: false, port });
    }
    res.json(Object.assign({ ok: true, port }, data));
}

// "A new version on GitHub": the check reads the git remote (cached in
// update.js); the run starts the detached script that pulls the code, stops
// every role and the panel, and starts the panel again.
async function onUpdateCheck(req, res) {
    try {
        const raw = String((req.query && req.query.force) || '').toLowerCase();
        const force = raw === '1' || raw === 'true' || raw === 'yes';
        res.json(Object.assign({ ok: true }, await update.check(force)));
    } catch (e) {
        bad(res, 500, String(e));
    }
}

function onUpdateStatus(req, res) {
    try {
        res.json(update.status());
    } catch (e) {
        bad(res, 500, String(e));
    }
}

async function onUpdateRun(req, res) {
    try {
        // The web update is off unless the node opted in: it runs new code as
        // root, so a panel session alone must not be able to start it
        // (audit 2026-12-14, H-2).
        if (!update.enabled()) {
            return bad(res, 403, 'the web update is disabled ' +
                '(WEBUI_ALLOW_UPDATE=0): update by hand or drop the variable');
        }
        // A stray POST must not stop the whole node: the panel sends this only
        // from the confirmation dialog.
        if (!(req.body || {}).confirm) {
            return bad(res, 400, 'confirm required: the update stops every role');
        }
        const state = await update.check(true);
        if (!state.behind) {
            return bad(res, 409, state.reason || 'no update available');
        }
        const launched = update.start(state.tag || null);
        res.json({ ok: true, started: true, pid: launched.pid,
                   offset: launched.offset, commits: state.behind });
    } catch (e) {
        bad(res, 500, String(e));
    }
}

async function onClusterStatus(req, res) {
    const port = parseInt(req.query.port, 10) || 8000;
    const queue = await fetchJson(`http://127.0.0.1:${port}/queue-status`);
    res.json({ ok: true, master_reachable: Boolean(queue), queue });
}

function onLog(req, res) {
    try {
        const id = req.query.id || (procs.list().find((p) => p.kind === 'master') || {}).id;
        if (!id) return res.json({ ok: true, offset: 0, chunk: '' });
        const offset = parseInt(req.query.offset, 10);
        res.json(Object.assign({ ok: true }, procs.readLog(id, offset)));
    } catch (e) {
        bad(res, 500, String(e));
    }
}
