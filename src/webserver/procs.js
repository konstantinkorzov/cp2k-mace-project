'use strict';

/**
  * Process manager for the web panel.
 *
  * Launches master (src/master/main.py), worker (src/worker/template_worker.py) and the
  * MACE pipeline (mace_pipeline/run_mace.py) as child processes, watching ports
  * and results directories so several masters can live in one container at the
  * same time.
 *
  * Rules:
  *   * a master always gets a FREE port (from 8000 upwards by default);
  *   * every master has its own results directory: results, results-8001, ...
  *     (a directory where a live main.py already runs is not reused - checked
  *     by <dir>/main.pid);
  *   * passwords are passed through the environment (MASTER_PASSWORD / WORKER_PASSWORD),
  *     so they do not show up in ps;
  *   * stdout+stderr of every process go to logs/processes/<id>.log.
 */

const fs = require('fs');
const path = require('path');
const net = require('net');
const http = require('http');
const { spawn } = require('child_process');
const pidstate = require('./pidstate');

const ROOT = path.resolve(__dirname, '..', '..');
const LOG_DIR = path.join(ROOT, 'logs', 'processes');
// The worker writes its own status here (see src/dftnet/worker/status.py):
// a worker has no port, so the panel reads the file by the pid it shows.
const WORKER_STATUS_DIR = path.join(ROOT, 'logs', 'workers', 'status');
const REGISTRY = path.join(ROOT, 'results', 'panel_processes.json');
// The store the start dialog lists wallets from; a master in results-<port>
// shares it with --wallet-dir instead of starting with no wallets at all.
const WALLET_DIR = path.join(ROOT, 'results', 'wallets');
fs.mkdirSync(LOG_DIR, { recursive: true });
fs.mkdirSync(path.dirname(REGISTRY), { recursive: true });

const processes = new Map(); // id -> record
let counter = 0;

function isAlive(pid) {
    // Zombies count as dead (see pidstate.js): kill(pid, 0) says "alive",
    // but a zombie cannot be stopped - only its parent can reap it.
    return pidstate.alive(pid);
}

function portFree(port) {
    return new Promise((resolve) => {
        const srv = net.createServer();
        srv.once('error', () => resolve(false));
        srv.once('listening', () => srv.close(() => resolve(true)));
        srv.listen(port, '0.0.0.0');
    });
}

function usedPorts() {
    const set = new Set();
    for (const rec of processes.values()) {
        if (rec.port && isAlive(rec.pid)) set.add(rec.port);
    }
    return set;
}

async function pickPort(from) {
    const used = usedPorts();
    for (let p = from; p < from + 100; p++) {
        if (used.has(p)) continue;
        // eslint-disable-next-line no-await-in-loop
        if (await portFree(p)) return p;
    }
    throw new Error('no free ports in the range ' + from + '..' + (from + 100));
}

/** Is main.py alive in this directory (by main.pid). */
function dirBusy(dir) {
    try {
        const pid = parseInt(fs.readFileSync(path.join(dir, 'main.pid'), 'utf8').trim(), 10);
        return Number.isInteger(pid) && isAlive(pid);
    } catch (e) {
        return false;
    }
}

function pickDir(port) {
    const candidates = ['results', `results-${port}`];
    for (const name of candidates) {
        const abs = path.join(ROOT, name);
        if (!dirBusy(abs)) return abs;
    }
    return path.join(ROOT, `results-${port}-${Date.now() % 10000}`);
}

function resolveDir(dir) {
    // directories the panel launches must be inside the project: otherwise a
    // name/path from a web form writes outside it
    if (!dir) return null;
    const abs = path.resolve(ROOT, String(dir));
    if (abs !== ROOT && !abs.startsWith(ROOT + path.sep)) {
        throw new Error('the directory must be inside the project');
    }
    return abs;
}

/** Default master port from the merged config (key "port"). */
function configuredMasterPort() {
    try {
        const overlay = require('./config_overlay');
        const raw = overlay.loadConfigDoc(
            path.join(ROOT, 'src', 'config.json'),
            path.join(ROOT, 'results', 'config.local.json'));
        const entry = raw.port;
        const value = (entry && typeof entry === 'object' && 'value' in entry) ? entry.value : entry;
        const port = parseInt(value, 10);
        return Number.isInteger(port) && port > 0 && port < 65536 ? port : 8000;
    } catch (e) {
        return 8000;
    }
}

function start(rec, cmd, args, extraEnv) {
    const logFile = path.join(LOG_DIR, rec.id + '.log');
    // A reused id (worker-4.log from an old run) must not keep the old text at
    // the top: log discovery looks for the start line, and the appended log
    // showed another run in the Worker log (no current SCF projection).
    const fd = fs.openSync(logFile, 'w');
    fs.writeSync(fd, `\n=== ${new Date().toISOString()} start: ${cmd} ${args.join(' ')}\n`);

    const child = spawn(cmd, args, {
        cwd: ROOT,
        env: Object.assign({}, process.env, extraEnv || {}),
        stdio: ['ignore', fd, fd],
        // Its own process group: Stop must take away the CP2K that the worker
        // (or the master's verification) started. Killing only the parent left
        // CP2K orphaned - running, untracked, and a zombie for ever when PID 1
        // is `sleep infinity` (pidstate.signalTree sends to the whole group).
        detached: true,
    });
    try { fs.closeSync(fd); } catch (e) { /* already closed */ }

    rec.pid = child.pid;
    rec.logFile = logFile;
    rec.startedAt = Date.now();
    rec.exitCode = null;
    rec.endedAt = null;

    child.on('exit', (code, signal) => {
        rec.exitCode = code;
        rec.signal = signal;
        rec.endedAt = Date.now();
        saveRegistry();
    });
    child.on('error', (err) => {
        rec.error = String(err);
        rec.endedAt = Date.now();
        saveRegistry();
    });

    processes.set(rec.id, rec);
    saveRegistry();
    return rec;
}

function logTail(rec, lines = 10) {
    // The last lines of a process log (empty string when unreadable). The
    // failure reason ("[Master] FAIL ...") can be buried under the exit
    // lines the process prints, so it is always included.
    try {
        const text = fs.readFileSync(rec.logFile, 'utf8');
        const all = text.split('\n').map((l) => l.trimEnd()).filter(Boolean);
        const tail = all.slice(-lines);
        if (!tail.some((l) => l.includes('FAIL'))) {
            for (let i = all.length - 1; i >= 0; i -= 1) {
                if (all[i].includes('FAIL')) {
                    tail.unshift(all[i]);
                    break;
                }
            }
        }
        return tail.join('\n').trim();
    } catch (e) {
        return '';
    }
}

async function diedImmediately(rec, ms = 1500) {
    // Did the process exit right after the start (bad wallet, bad args)?
    //
    // A master/worker that cannot open its wallet exits with code 2 in about a
    // second, and the API used to answer ok - the operator saw "started" and a
    // dead process. We wait a moment and turn that into an error with the log
    // tail, which names the wallet or the password problem.
    const deadline = Date.now() + ms;
    while (Date.now() < deadline) {
        if (rec.endedAt || rec.exitCode !== null) return true;
        await new Promise((resolve) => setTimeout(resolve, 100));
    }
    return false;
}

function addRecord(kind, name) {
    counter += 1;
    return {
        id: `${kind}-${counter}`,
        kind,
        name,
    };
}

// ---------- persistence: the panel survives its own restart ----------

function procCmdline(pid) {
    // The command line of a live process (argv), or null when /proc is absent.
    try {
        return fs.readFileSync(`/proc/${pid}/cmdline`, 'utf8').split('\0').filter(Boolean);
    } catch (e) {
        return null;
    }
}

function argValue(argv, flag) {
    const i = argv.indexOf(flag);
    return i >= 0 && i + 1 < argv.length ? argv[i + 1] : null;
}

function argList(argv, flag) {
    const out = [];
    for (let i = 0; i < argv.length - 1; i += 1) {
        if (argv[i] === flag) out.push(argv[i + 1]);
    }
    return out;
}

/** The element filter the worker ACTUALLY runs with (argv beats the record).
 *
 * The registry used to drop elementFilter on restart and the page fell back to
 * the default Cu while the live worker still filtered Ag (it was started with
 * --element-filter Ag). Read the live command line first; the saved record is
 * only a fallback when /proc is not available.
 */
function workerFilterOf(rec) {
    const argv = rec && rec.pid ? procCmdline(rec.pid) : null;
    if (argv && argv.length) return argValue(argv, '--element-filter') || '';
    return String((rec && rec.elementFilter) || '').trim();
}

function matchesProcess(pid, kind, rec) {
    const argv = procCmdline(pid);
    if (!argv) return true;   // no /proc: PID liveness is all we have
    const scripts = {
        master: ['src/master/main.py'],
        worker: ['src/worker/template_worker.py'],
        mace: ['mace_pipeline/run_mace.py'],
    }[kind] || [];
    if (!scripts.length || !scripts.some((s) => argv.join(' ').includes(s))) {
        return false;
    }
    if (kind === 'master' && rec.port) {
        return argValue(argv, '--port') === String(rec.port);
    }
    if (kind === 'worker' && rec.name) {
        return argValue(argv, '--name') === String(rec.name);
    }
    return true;
}

function bumpCounter(id) {
    const m = /-(\d+)$/.exec(String(id));
    if (m) counter = Math.max(counter, parseInt(m[1], 10));
}

/** The panel log of a process, recognised by what its start line contains. */
function guessLog(needles) {
    const parts = (needles || []).filter(Boolean);
    if (!parts.length) return null;
    const files = [];
    try {
        for (const name of fs.readdirSync(LOG_DIR)) {
            if (!name.endsWith('.log')) continue;
            const file = path.join(LOG_DIR, name);
            try {
                files.push({ file, name, mtime: fs.statSync(file).mtimeMs });
            } catch (e) { /* gone */ }
        }
    } catch (e) {
        return null;
    }
    // Newest first: the live log is the most recently written one. The whole
    // file is searched (up to 8 MB): an old appended log carried its start
    // line far past the first 4 KB, which used to make the panel pick a stale
    // worker-1.log from another day.
    files.sort((a, b) => b.mtime - a.mtime);
    for (const f of files) {
        let text = '';
        try {
            const size = Math.min(fs.statSync(f.file).size, 8 * 1024 * 1024);
            const fd = fs.openSync(f.file, 'r');
            const buf = Buffer.alloc(size);
            const n = fs.readSync(fd, buf, 0, size, 0);
            fs.closeSync(fd);
            text = buf.slice(0, n).toString('utf8');
        } catch (e) { continue; }
        if (parts.every((p) => text.includes(p))) return f;
    }
    return null;
}

/** Processes of this project that /proc shows but the registry does not. */
function scanKnownProcesses() {
    const out = [];
    let names = [];
    try { names = fs.readdirSync('/proc'); } catch (e) { return out; }
    for (const name of names) {
        if (!/^\d+$/.test(name)) continue;
        const pid = Number(name);
        if (pid === process.pid) continue;
        const argv = procCmdline(pid);
        if (!argv || !argv.length) continue;
        const line = argv.join(' ');
        let kind = null;
        if (line.includes('src/master/main.py')) kind = 'master';
        else if (line.includes('src/worker/template_worker.py')) kind = 'worker';
        else if (line.includes('mace_pipeline/run_mace.py')) kind = 'mace';
        if (!kind) continue;
        const rec = {
            kind, pid, adopted: true, external: true,
            wallet: argValue(argv, '--wallet'),
            rewardAddress: argValue(argv, '--reward-address'),
            masters: [], peers: [], startedAt: Date.now(),
        };
        if (kind === 'master') {
            const port = parseInt(argValue(argv, '--port'), 10);
            rec.port = Number.isInteger(port) ? port : null;
            rec.dir = argValue(argv, '--results-dir');
            rec.name = `master${rec.port ? ' :' + rec.port : ''}`;
            rec.peers = argList(argv, '--peer');
        } else if (kind === 'worker') {
            rec.name = argValue(argv, '--name') || `worker ${pid}`;
            rec.masters = argList(argv, '--master');
            rec.elementFilter = argValue(argv, '--element-filter') || null;
        } else {
            rec.name = 'MACE ' + (argValue(argv, '--element') || '');
            rec.args = argv.slice(argv.indexOf('mace_pipeline/run_mace.py') + 1);
        }
        let log = guessLog(kind === 'master'
            ? ['src/master/main.py', rec.port ? `--port ${rec.port}` : '']
            : kind === 'worker'
                ? ['src/worker/template_worker.py', `--name ${rec.name}`]
                : ['mace_pipeline/run_mace.py']);
        // A role started by hand logs to the SHARED logs/master.log (or
        // logs/worker.log), while logs/processes/ may still hold an older
        // file for the same port. Prefer whichever was written last, so the
        // panel shows the live log instead of a stale one.
        const shared = kind === 'master' ? path.join(ROOT, 'logs', 'master.log')
            : kind === 'worker' ? path.join(ROOT, 'logs', 'worker.log') : null;
        if (shared && fs.existsSync(shared)) {
            const sharedMtime = fs.statSync(shared).mtimeMs;
            if (!log || sharedMtime > fs.statSync(log.file).mtimeMs) {
                log = { file: shared, name: path.basename(shared),
                        mtime: sharedMtime };
            }
        }
        rec.id = log ? path.basename(log.name, '.log') : `${kind}-r${pid}`;
        rec.logFile = log ? log.file : path.join(LOG_DIR, rec.id + '.log');
        if (!log) {
            // Roles started by run.sh/container_start.sh write to the shared
            // logs/master.log and logs/worker.log, not to logs/processes/.
            const shared = kind === 'master' ? path.join(ROOT, 'logs', 'master.log')
                : kind === 'worker' ? path.join(ROOT, 'logs', 'worker.log') : null;
            if (shared && fs.existsSync(shared)) rec.logFile = shared;
        }
        out.push(rec);
    }
    return out;
}

function saveRegistry() {
    const data = [];
    for (const rec of processes.values()) {
        if (!rec.pid || !isAlive(rec.pid)) continue;
        data.push({
            id: rec.id, kind: rec.kind, name: rec.name, pid: rec.pid,
            port: rec.port || null, dir: rec.dir || null,
            masters: rec.masters || [], peers: rec.peers || [],
            wallet: rec.wallet || null, reward_address: rec.rewardAddress || null,
            priority: rec.priority || null,
            elementFilter: rec.kind === 'worker' ? (workerFilterOf(rec) || null) : null,
            verbose: rec.verbose,
            args: rec.args || null, startedAt: rec.startedAt || null,
            logFile: rec.logFile || null,
        });
    }
    try {
        const tmp = REGISTRY + '.tmp';
        fs.writeFileSync(tmp, JSON.stringify(data, null, 2));
        fs.renameSync(tmp, REGISTRY);
    } catch (e) { /* the panel must run even if the registry cannot be written */ }
}

function restoreProcesses() {
    let saved = [];
    try {
        saved = JSON.parse(fs.readFileSync(REGISTRY, 'utf8'));
    } catch (e) {
        saved = [];
    }
    if (!Array.isArray(saved)) saved = [];
    for (const rec of saved) {
        if (!rec || !rec.kind || !rec.id || !isAlive(rec.pid)) continue;
        if (!matchesProcess(rec.pid, rec.kind, rec)) continue;
        rec.adopted = true;
        rec.rewardAddress = rec.rewardAddress || rec.reward_address || null;
        if (rec.kind === 'worker') {
            rec.elementFilter = workerFilterOf(rec) || rec.elementFilter || null;
        }
        // Re-resolve the log from the live command line: a saved logFile could
        // point at a stale file left by an older process with the same id.
        const liveLog = guessLog(rec.kind === 'master'
            ? ['src/master/main.py', rec.port ? `--port ${rec.port}` : '']
            : rec.kind === 'worker'
                ? ['src/worker/template_worker.py', `--name ${rec.name}`]
                : ['mace_pipeline/run_mace.py']);
        if (liveLog) rec.logFile = liveLog.file;
        if (!rec.logFile) rec.logFile = path.join(LOG_DIR, rec.id + '.log');
        processes.set(rec.id, rec);
        bumpCounter(rec.id);
    }
    // A process started before this registry existed (or after results/ was
    // wiped) is still ours: adopt whatever /proc shows, so it can be stopped.
    for (const rec of scanKnownProcesses()) {
        if ([...processes.values()].some((r) => r.pid === rec.pid)) continue;
        processes.set(rec.id, rec);
        bumpCounter(rec.id);
    }
    saveRegistry();
}

/** The live master of this box: a panel process or a role that /proc shows. */
function masterRunning() {
    adoptNewProcesses();
    for (const rec of processes.values()) {
        if (rec.kind === 'master' && isAlive(rec.pid)) return rec;
    }
    return null;
}

/** The live MACE pipeline of this box: one at a time (an adopted one too). */
function maceRunning() {
    adoptNewProcesses();
    for (const rec of processes.values()) {
        if (rec.kind === 'mace' && isAlive(rec.pid)) return rec;
    }
    // A pipeline started just now (or outside the panel) may not be adopted yet.
    for (const rec of scanKnownProcesses()) {
        if (rec.kind === 'mace' && isAlive(rec.pid)) return rec;
    }
    return null;
}

function masterBusyText(rec) {
    return 'a master is already running'
        + (rec && rec.port ? ` on port ${rec.port}` : '')
        + ': the panel runs one master at a time - stop it first';
}

async function startMaster(opts = {}) {
    // ONE master per panel. The page locks Element, Port and Settings while a
    // master runs, and this guard is what makes that a rule for a second tab, a
    // stale page or a role started from the CLI: two masters in one results
    // store (two chains, two Settings blocks, one config.json rewritten under a
    // live master) was the confusing case.
    const busy = masterRunning();
    if (busy) throw new Error(masterBusyText(busy));
    if (dirBusy(path.join(ROOT, 'results'))) {
        throw new Error('a master is already running in results/: stop it first');
    }
    // Pool style: the role takes a payout address, not a wallet. The address is
    // checked here for a fast refusal; the master checks the bech32 checksum
    // itself and exits with its own message.
    const rewardAddress = String(opts.rewardAddress || '').trim();
    if (!rewardAddress) {
        throw new Error('a payable reward address is required (dft1...): '
            + 'the master pays its block share there and needs no wallet');
    }
    if (!ADDRESS_RE.test(rewardAddress)) {
        throw new Error('the reward address must be a dft1... address (63 characters)');
    }
    let port = parseInt(opts.port, 10);
    if (!Number.isInteger(port) || port <= 0) {
        port = await pickPort(configuredMasterPort());
    } else if (!(await portFree(port))) {
        throw new Error(`port ${port} is busy - choose another one or leave "auto"`);
    }

    let dir = resolveDir(opts.dir);
    if (dir && dirBusy(dir)) throw new Error(`a master is already running in ${dir}`);
    if (!dir) dir = pickDir(port);

    const rec = addRecord('master', opts.name || `master :${port}`);
    rec.port = port;
    rec.dir = dir;
    rec.rewardAddress = rewardAddress;

    const args = ['src/master/main.py', '--port', String(port), '--results-dir', dir,
        '--reward-address', rewardAddress];
    const peers = (opts.peers || []).map((p) => String(p).trim()).filter(Boolean);
    for (const peer of peers) args.push('--peer', peer);
    rec.peers = peers;

    start(rec, 'python3', args, {});
    if (await diedImmediately(rec)) {
        const tail = logTail(rec);
        processes.delete(rec.id);
        throw new Error(`the master exited right after the start (code ${rec.exitCode});`
            + ` the log says:\n${tail}`);
    }
    return publicRecord(rec);
}

async function startWorker(opts = {}) {
    let name = String(opts.name || '').trim();
    if (!name) {
        let n = 1;
        const taken = new Set([...processes.values()]
            .filter((r) => r.kind === 'worker' && isAlive(r.pid)).map((r) => r.name));
        while (taken.has(`worker${n}`)) n += 1;
        name = `worker${n}`;
    }
    if ([...processes.values()].some((r) => r.kind === 'worker' && r.name === name
        && isAlive(r.pid))) {
        throw new Error(`a worker named ${name} is already running (name = wallet)`);
    }

    const masters = (opts.masters || []).map((m) => String(m).trim()).filter(Boolean);
    if (!masters.length) throw new Error('no master addresses known');
    // The paperclip: a preference, not a filter - the worker asks this master
    // first and the rest only when it has no task.
    const priority = String(opts.priority || '').trim().replace(/\/+$/, '');
    if (priority && !masters.includes(priority)) {
        throw new Error('the priority master is not in the list');
    }

    // Pool style: the worker only names the address it wants to be paid to; it
    // does not open a wallet, and the registration proves its NODE key, not the
    // address (a pool pays the address it is given).
    const rewardAddress = String(opts.rewardAddress || '').trim();
    if (!rewardAddress) {
        throw new Error('a payable reward address is required (dft1...): '
            + 'the block reward goes there, no wallet is needed');
    }
    if (!ADDRESS_RE.test(rewardAddress)) {
        throw new Error('the reward address must be a dft1... address (63 characters)');
    }
    // Optional operator element filter: the worker takes only templates of
    // this element and sends only_element with /get-template (old masters
    // ignore the field; old workers simply do not pass it).
    const elementFilter = String(opts.elementFilter || '').trim();
    if (elementFilter && !ELEMENT_RE.test(elementFilter)) {
        throw new Error('the element filter must be an element symbol (Au, Cu, Fe, ...)');
    }
    const rec = addRecord('worker', name);
    rec.masters = masters;
    rec.priority = priority || null;
    rec.rewardAddress = rewardAddress;
    rec.elementFilter = elementFilter || null;

    // v30.1: the panel starts the TEMPLATE worker. The v30 task worker is no
    // longer launched from here (the chain is built by templates).
    const ordered = priority
        ? [priority, ...masters.filter((m) => m !== priority)]
        : masters;
    const args = ['src/worker/template_worker.py', '--name', name,
        '--reward-address', rewardAddress];
    for (const url of ordered) args.push('--master', url);
    if (elementFilter) args.push('--element-filter', elementFilter);

    const env = { WORKER_MASTERS: masters.join(',') };
    if (elementFilter) env.WORKER_ELEMENT_FILTER = elementFilter;
    start(rec, 'python3', args, env);
    if (await diedImmediately(rec)) {
        const tail = logTail(rec);
        processes.delete(rec.id);
        throw new Error(`the worker exited right after the start (code ${rec.exitCode});`
            + ` the log says:\n${tail}`);
    }
    return publicRecord(rec);
}

/** Restart a running worker with another element filter (same name, payout
 *  and masters). The old process and its CP2K child are stopped first; the
 *  call refuses when the worker does not exit in time. */
async function restartWorker(id, opts = {}) {
    const rec = find(id);
    if (!rec || rec.kind !== 'worker') throw new Error('worker not found');
    if (!isAlive(rec.pid)) throw new Error('the worker is not running');
    const elementFilter = String(opts.elementFilter || '').trim();
    if (elementFilter && !ELEMENT_RE.test(elementFilter)) {
        throw new Error('the element filter must be an element symbol (Au, Cu, Fe, ...)');
    }
    const argv = procCmdline(rec.pid) || [];
    const name = rec.name || argValue(argv, '--name') || 'worker1';
    const rewardAddress = rec.rewardAddress
        || argValue(argv, '--reward-address') || '';
    const masters = (Array.isArray(rec.masters) && rec.masters.length)
        ? rec.masters.slice() : argList(argv, '--master');
    const priority = rec.priority || null;
    if (!rewardAddress) {
        throw new Error('the reward address of the running worker is unknown');
    }
    if (!masters.length) {
        throw new Error('the master list of the running worker is unknown');
    }
    const oldPid = rec.pid;
    stop(id);
    const deadline = Date.now() + 12000;
    while (isAlive(oldPid) && Date.now() < deadline) {
        await new Promise((resolve) => setTimeout(resolve, 100));
    }
    if (isAlive(oldPid)) {
        throw new Error('the worker did not stop in 12 s - not restarting');
    }
    processes.delete(id);
    saveRegistry();
    return startWorker({ name, rewardAddress, priority, masters, elementFilter });
}

const ELEMENT_RE = /^[A-Za-z][A-Za-z0-9._-]{0,63}$/;
// A payable hybrid address: bech32 dft1 + 59 data characters. The master and
// the worker check the checksum themselves; this is only a fast panel check.
const ADDRESS_RE = /^dft1[0-9ac-hj-np-z]{59}$/;

function startMace(opts = {}) {
    const busy = maceRunning();
    if (busy) {
        throw new Error(`a MACE pipeline is already running (${busy.name || busy.id}, `
            + `pid ${busy.pid}) - stop it first`);
    }
    const args = ['mace_pipeline/run_mace.py'];
    if (opts.element) {
        if (!ELEMENT_RE.test(String(opts.element))) {
            throw new Error('invalid system name (latin letters/digits/._-)');
        }
        args.push('--element', String(opts.element));
    }
    if (opts.resultsDir) args.push('--results-dir', resolveDir(opts.resultsDir));
    if (opts.outputDir) args.push('--output-dir', resolveDir(opts.outputDir));
    // Final CP2K on the relaxed structures: the panel checkbox decides explicitly.
    if (opts.finalDft === true) args.push('--final-dft');
    else if (opts.finalDft === false) args.push('--no-final-dft');
    // Model: if given, training is skipped (run_mace understands that);
    // otherwise training starts from foundation_model in mace_pipeline/config.json
    // (by default the pretrained MACE-MP-0 from the image).
    if (opts.model) args.push('--model', String(opts.model));

    const rec = addRecord('mace', 'MACE ' + (opts.element || ''));
    rec.args = args.slice(1);
    start(rec, 'python3', args, {});
    return publicRecord(rec);
}

/** Output directory the MACE pipeline will use for this start request. */
function maceOutputDir(opts = {}) {
    if (opts.outputDir) {
        const dir = resolveDir(opts.outputDir);
        if (dir) return dir;
    }
    try {
        const cfg = JSON.parse(fs.readFileSync(
            path.join(ROOT, 'mace_pipeline', 'config.json'), 'utf8'));
        return path.resolve(path.join(ROOT, 'mace_pipeline'),
            String(cfg.output_dir || '../mace_output'));
    } catch (e) {
        return path.join(ROOT, 'mace_output');
    }
}

/** Is there an unfinished MACE checkpoint that a Start click will resume? */
function macePlan(opts = {}) {
    let element = String(opts.element || '').trim();
    if (!element) {
        try {
            element = String(JSON.parse(fs.readFileSync(
                path.join(ROOT, 'mace_pipeline', 'config.json'), 'utf8'
            )).element || 'Cu');
        } catch (e) { element = 'Cu'; }
    }
    const safe = element.replace(/[^A-Za-z0-9_.-]/g, '_') || 'system';
    const file = path.join(maceOutputDir(opts), `mace_state_${safe}.json`);
    try {
        const st = JSON.parse(fs.readFileSync(file, 'utf8'));
        return {
            ok: true,
            resumable: !st.complete,
            stage: st.stage || null,
            updated_at: st.updated_at || null,
            results: Object.keys(st.results || {}).length,
        };
    } catch (e) {
        return { ok: true, resumable: false, stage: null, results: 0 };
    }
}

/** The element and output directory a MACE request of the panel refers to. */
function maceTarget(opts = {}) {
    let element = String(opts.element || '').trim();
    if (!element) {
        try {
            element = String(JSON.parse(fs.readFileSync(
                path.join(ROOT, 'mace_pipeline', 'config.json'), 'utf8'
            )).element || 'Cu');
        } catch (e) { element = 'Cu'; }
    }
    // Same rule as startMace: `element` becomes a path component and an argv
    // entry in every MACE function (maceFinal/maceRetry/maceSetPause). ".."
    // passed the old sanitizer and pointed fdDir at dft_final/.. (audit
    // 2026-12-29, H8).
    if (!ELEMENT_RE.test(String(element))) {
        throw new Error('invalid system name (latin letters/digits/._-)');
    }
    const safe = String(element).replace(/[^A-Za-z0-9_.-]/g, '_') || 'system';
    let outputDir = null;
    try {
        outputDir = maceOutputDir({ outputDir: opts.outputDir });
    } catch (e) {
        throw new Error('the directory must be inside the project');
    }
    return { element, safe, outputDir };
}

function macePauseFile(target) {
    return path.join(target.outputDir, `mace_pause_${target.safe}.flag`);
}

function maceRetryFile(target) {
    return path.join(target.outputDir, `mace_retry_${target.safe}.json`);
}

/** Pause/resume the pipeline: one flag file, the pipeline and CP2K obey it. */
function maceSetPause(opts = {}) {
    const target = maceTarget(opts);
    const file = macePauseFile(target);
    if (opts.paused) {
        fs.mkdirSync(target.outputDir, { recursive: true });
        fs.writeFileSync(file, JSON.stringify({ paused: true, at: Date.now() / 1000 }));
    } else {
        try { fs.unlinkSync(file); } catch (e) { /* already resumed */ }
    }
    return { ok: true, paused: fs.existsSync(file), element: target.element };
}

/** Convergence of a legacy final CP2K run (a record written before
 * `scf_converged` existed): read the worker's project JSON or the CP2K log
 * of that size. Returns { converged: true|false|null, steps: number|null }. */
function legacyScfState(fdDir, n) {
    let names;
    try { names = fs.readdirSync(fdDir); } catch (e) { return { converged: null, steps: null }; }
    const tag = `_mace_n${Number(n)}_`;
    const pick = (suffix) => {
        const files = names.filter((name) => name.includes(tag)
                && name.endsWith(suffix) && !name.startsWith('final_n')
                && !name.endsWith('.failed.json'))
            .map((name) => {
                const full = path.join(fdDir, name);
                let mtime = 0;
                try { mtime = fs.statSync(full).mtimeMs; } catch (e) { mtime = 0; }
                return { full, mtime };
            })
            .sort((a, b) => b.mtime - a.mtime);
        return files.length ? files[0].full : null;
    };
    let tail = '';
    const outPath = pick('.out');
    if (outPath) {
        try {
            const st = fs.statSync(outPath);
            const len = Math.min(st.size, 65536);
            const buf = Buffer.alloc(len);
            const fd = fs.openSync(outPath, 'r');
            try {
                fs.readSync(fd, buf, 0, len, st.size - len);
            } finally {
                fs.closeSync(fd);
            }
            tail = buf.toString('utf8');
        } catch (e) { tail = ''; }
    }
    const stepsInTail = () => {
        // Last SCF step row of the output = the MAX_SCF limit when the run
        // ended with "SCF run NOT converged" (no "converged in N steps").
        const rows = [...tail.matchAll(/^\s*(\d+)\s+(?:OT\s+\S+|\S+\/Diag\.)/gm)];
        return rows.length ? (Number(rows[rows.length - 1][1]) || null) : null;
    };
    const jsonPath = pick('.json');
    if (jsonPath) {
        try {
            const d = JSON.parse(fs.readFileSync(jsonPath, 'utf8'));
            if (d && typeof d.scf_converged === 'boolean') {
                const steps = Number(d.scf_steps);
                return { converged: d.scf_converged,
                         steps: Number.isFinite(steps) && steps > 0
                             ? steps : stepsInTail() };
            }
        } catch (e) { /* fall through to the CP2K log */ }
    }
    if (/SCF run NOT converged/i.test(tail)) {
        return { converged: false, steps: stepsInTail() };
    }
    const m = tail.match(/SCF run converged in\s+(\d+)\s+steps/i);
    if (m) return { converged: true, steps: Number(m[1]) || null };
    return { converged: null, steps: null };
}

/** Last SCF step of the newest CP2K .out of size n and the MAX_SCF of its
 * input. The pipeline's `current` marker is absent for a process started by
 * an older build (or between checkpoints), so the running size would look
 * like plain "pending": the output file still shows how far the SCF is. */
function cp2kRunProgress(fdDir, n) {
    let names;
    try { names = fs.readdirSync(fdDir); } catch (e) { return null; }
    const tag = `_mace_n${Number(n)}_`;
    const outs = names.filter((name) => name.includes(tag)
            && name.endsWith('.out') && !name.startsWith('final_n'))
        .map((name) => {
            const full = path.join(fdDir, name);
            let mtime = 0;
            try { mtime = fs.statSync(full).mtimeMs; } catch (e) { mtime = 0; }
            return { full, mtime };
        })
        .sort((a, b) => b.mtime - a.mtime);
    if (!outs.length) return null;
    let tail = '';
    try {
        const st = fs.statSync(outs[0].full);
        const len = Math.min(st.size, 65536);
        const buf = Buffer.alloc(len);
        const fd = fs.openSync(outs[0].full, 'r');
        try {
            fs.readSync(fd, buf, 0, len, st.size - len);
        } finally {
            fs.closeSync(fd);
        }
        tail = buf.toString('utf8');
    } catch (e) { tail = ''; }
    const rows = [...tail.matchAll(/^\s*(\d+)\s+(?:OT\s+\S+|\S+\/Diag\.)/gm)];
    if (!rows.length) return null;
    const step = Number(rows[rows.length - 1][1]) || null;
    let maxScf = null;
    try {
        const inpPath = outs[0].full.replace(/\.out$/, '.inp');
        const text = fs.readFileSync(inpPath, 'utf8');
        const m = text.match(/^\s*MAX_SCF\s+(\d+)/mi);
        if (m) maxScf = Number(m[1]) || null;
    } catch (e) { /* the input may be gone; the step is still useful */ }
    return { step, max_scf: maxScf };
}

/** Progress table of the final CP2K runs, read from the checkpoint. */
function maceFinal(opts = {}) {
    const target = maceTarget(opts);
    const running = Boolean(maceRunning());
    const paused = fs.existsSync(macePauseFile(target));
    const stateFile = path.join(target.outputDir, `mace_state_${target.safe}.json`);
    const out = {
        ok: true, element: target.element, running, paused,
        complete: false, stage: null, current: null, rows: [], updated_at: null,
    };
    let st;
    try {
        st = JSON.parse(fs.readFileSync(stateFile, 'utf8'));
    } catch (e) {
        return out;
    }
    if (!st || typeof st !== 'object') return out;
    const results = st.results || {};
    const prog = st.final_progress || {};
    const dataMax = parseInt(st.data_max, 10) || 0;
    const current = st.current && typeof st.current === 'object' ? st.current : null;
    out.complete = Boolean(st.complete);
    out.stage = st.stage || null;
    out.updated_at = st.updated_at || null;
    if (current) {
        out.current = {
            n: Number(current.n) || null,
            rung: current.rung ? String(current.rung) : null,
            retry: Boolean(current.retry),
            started_at: current.started_at || null,
        };
    }
    const fdDir = path.join(target.outputDir, 'dft_final', target.safe);
    const sizes = Object.keys(results).map(Number)
        .filter((n) => Number.isInteger(n) && n > 0)
        .sort((a, b) => a - b);
    for (const n of sizes) {
        if (dataMax && n > dataMax) continue;
        const row = results[n] || results[String(n)] || {};
        const fin = row.final && typeof row.final === 'object' ? row.final : null;
        const live = prog[String(n)] && typeof prog[String(n)] === 'object'
            ? prog[String(n)] : {};
        let status = 'pending';
        let elapsed = null;
        let startedAt = null;
        let error = null;
        let rung = live.rung ? String(live.rung) : null;
        let attempts = parseInt(live.attempts, 10) || 0;
        let history = Array.isArray(live.attempts_log) ? live.attempts_log
            : (fin && Array.isArray(fin.retry_history) ? fin.retry_history : []);
        if (fin) {
            status = fin.ok ? 'done' : 'failed';
            elapsed = typeof fin.elapsed_sec === 'number' ? fin.elapsed_sec : null;
            error = fin.ok ? null : String(fin.error || '');
            rung = fin.rung ? String(fin.rung) : rung;
            if (!attempts && Array.isArray(fin.retry_history)) {
                attempts = fin.retry_history.length;
            }
            if (fin.ok && fin.scf_converged === undefined) {
                // Legacy record (written before scf_converged was stored): a
                // run that hit MAX_SCF without "SCF run converged" said ok
                // there. Show it as failed with Retry, not as a result.
                const st = legacyScfState(fdDir, n);
                if (st.converged === false) {
                    status = 'failed';
                    error = 'final CP2K failed (SCF did not converge'
                        + (st.steps ? ` (${st.steps} steps)` : '') + ')';
                    rung = rung || 'consensus';
                }
            }
        }
        if (current && Number(current.n) === n) {
            startedAt = current.started_at || live.started_at || null;
            rung = current.rung ? String(current.rung) : rung;
            if (!running) {
                // The checkpoint remembers a run whose process is gone: the
                // next Start continues it from the wavefunction it left.
                status = 'interrupted';
                error = null;
            } else {
                status = current.retry ? 'retrying' : 'running';
                error = null;
            }
        } else if (!fin && live.status === 'failed') {
            status = 'failed';
            error = live.error ? String(live.error) : null;
            elapsed = typeof live.elapsed_sec === 'number' ? live.elapsed_sec : null;
        } else if (!fin && (live.status === 'running' || live.status === 'retrying')
                   && !running) {
            status = 'interrupted';
        }
        // The CP2K step for a size that is not finished yet: a pending size
        // whose process started before the checkpoint had `current`, the
        // running/retrying one, or one interrupted mid-run.
        let scfStep = null;
        let scfMax = null;
        if (['pending', 'running', 'retrying', 'interrupted'].includes(status)) {
            const prog = cp2kRunProgress(fdDir, n);
            if (prog) {
                scfStep = prog.step;
                scfMax = prog.max_scf;
            }
        }
        out.rows.push({
            n, status, elapsed_sec: elapsed, started_at: startedAt,
            error, rung, attempts, history,
            scf_step: scfStep, scf_max: scfMax,
            retryable: status === 'failed',
        });
    }
    return out;
}

/** Retry failed final CP2K sizes: one retry-only pipeline or a queued request. */
function maceRetry(opts = {}) {
    const target = maceTarget(opts);
    const raw = Array.isArray(opts.sizes) ? opts.sizes : [opts.n];
    const sizes = Array.from(new Set(raw.map((v) => parseInt(v, 10))
        .filter((v) => Number.isInteger(v) && v > 0)))
        .sort((a, b) => a - b);
    if (!sizes.length) throw new Error('no size to retry');
    const busy = maceRunning();
    if (busy) {
        // One MACE pipeline at a time: the running pipeline drains this queue
        // in its final CP2K stage (before the next size and before the report).
        const file = maceRetryFile(target);
        let queued = [];
        try {
            const cur = JSON.parse(fs.readFileSync(file, 'utf8'));
            queued = Array.isArray(cur.sizes) ? cur.sizes : [];
        } catch (e) { queued = []; }
        const merged = Array.from(new Set([...queued.map((v) => parseInt(v, 10)), ...sizes]))
            .filter((v) => Number.isInteger(v) && v > 0)
            .sort((a, b) => a - b);
        fs.mkdirSync(target.outputDir, { recursive: true });
        fs.writeFileSync(file, JSON.stringify({ sizes: merged, at: Date.now() / 1000 }));
        return { ok: true, queued: true, sizes: merged, process: publicRecord(busy) };
    }
    const args = ['mace_pipeline/run_mace.py', '--element', target.element,
        '--retry-final', sizes.join(',')];
    if (opts.outputDir) args.push('--output-dir', target.outputDir);
    const rec = addRecord('mace', 'MACE retry ' + sizes.join(','));
    rec.args = args.slice(1);
    start(rec, 'python3', args, {});
    return { ok: true, queued: false, started: true, sizes, process: publicRecord(rec) };
}

function find(id) {
    return processes.get(id) || null;
}

function stop(id, signal = 'SIGTERM') {
    const rec = find(id);
    if (!rec) throw new Error('process not found');
    if (!isAlive(rec.pid)) {
        // Already dead (often a zombie left by PID 1): there is nothing to
        // signal, so forget the record and let the panel drop the row.
        processes.delete(rec.id);
        saveRegistry();
        return Object.assign(publicRecord(rec), { alive: false });
    }
    pidstate.signalTree(rec.pid, signal);
    setTimeout(() => {
        if (isAlive(rec.pid)) {
            pidstate.signalTree(rec.pid, 'SIGKILL');
        }
    }, 5000).unref();
    saveRegistry();
    return publicRecord(rec);
}

/** The element a worker computes right now, from its own status file.
 *
 * A worker has no port to ask: it writes logs/workers/status/<pid>.json on
 * every state change, and the panel reads it by the pid it already shows. The
 * fields are whitelisted and trimmed - the file is local, but it must not
 * become a way to put arbitrary text on the page.
 */
function readWorkerStatus(pid, dir) {
    if (!pid) return null;
    try {
        const st = JSON.parse(fs.readFileSync(
            path.join(dir || WORKER_STATUS_DIR, `${pid}.json`), 'utf8'));
        if (!st || Number(st.pid) !== Number(pid)) return null;
        const text = (v, max) => (typeof v === 'string' ? v.slice(0, max) : null);
        const num = (v) => (Number.isFinite(v) ? v : null);
        return {
            state: st.state === 'working' ? 'working' : 'idle',
            element: text(st.element, 64),
            potential: text(st.potential, 64),
            struct_id: text(st.struct_id, 128),
            n_atoms: num(st.n_atoms),
            dim: num(st.dim),
            last_element: text(st.last_element, 64),
            last_struct_id: text(st.last_struct_id, 128),
            master: text(st.master, 256),
            started_at: num(st.started_at),
            updated_at: num(st.updated_at),
        };
    } catch (e) {
        return null;   // no file yet, or it is being replaced
    }
}

function resetWorker(id) {
    // Drop the unfinished task without stopping the worker process. A running
    // CP2K is cancelled through a marker in the status directory; while idle
    // only the saved pending job is removed so the next cycle asks for fresh
    // work. The marker carries started_at so a late click cannot kill the NEXT
    // task (the worker ignores a marker from another task).
    const rec = find(id);
    if (!rec || rec.kind !== 'worker') throw new Error('worker not found');
    const pid = Number(rec.pid);
    if (!pid || !isAlive(pid)) throw new Error('worker is not running');
    const st = readWorkerStatus(pid);
    if (st && st.state === 'working') {
        fs.mkdirSync(WORKER_STATUS_DIR, { recursive: true });
        const marker = path.join(WORKER_STATUS_DIR, `${pid}.reset`);
        fs.writeFileSync(marker, JSON.stringify({
            at: Date.now() / 1000,
            started_at: st.started_at == null ? null : st.started_at,
        }));
        return { ok: true, pid, working: true };
    }
    const safe = String(rec.name || 'worker').replace(/[^A-Za-z0-9_-]/g, '_')
        .slice(0, 40) || 'worker';
    const job = path.join(ROOT, 'results', 'templates', `job-${safe}.json`);
    let cleared = false;
    try {
        fs.unlinkSync(job);
        cleared = true;
    } catch (e) {
        if (e.code !== 'ENOENT') throw new Error('cannot clear the saved job: ' + e.message);
    }
    return { ok: true, pid, working: false, cleared };
}

function masterHost(raw) {
    let s = String(raw == null ? '' : raw).trim();
    if (!s) return '';
    if (s.startsWith('push:')) s = s.slice(5).trim();
    if (!/^[a-z][a-z0-9+.-]*:\/\//i.test(s)) s = 'http://' + s;
    try {
        return String(new URL(s).hostname || '').toLowerCase();
    } catch (e) {
        return s.split(/[:/]/)[0].toLowerCase();
    }
}

/** Remove unreachable addresses from every live process record (memory + disk). */
function forgetAddresses(urls) {
    const hosts = new Set((Array.isArray(urls) ? urls : [urls])
        .map(masterHost).filter(Boolean));
    if (!hosts.size) return false;
    const gone = (value) => hosts.has(masterHost(value));
    let changed = false;
    for (const rec of processes.values()) {
        for (const key of ['masters', 'peers']) {
            if (!Array.isArray(rec[key])) continue;
            const kept = rec[key].filter((u) => !gone(u));
            if (kept.length !== rec[key].length) {
                rec[key] = kept;
                changed = true;
            }
        }
    }
    if (changed) saveRegistry();
    return changed;
}

function publicRecord(rec) {
    return {
        id: rec.id,
        kind: rec.kind,
        name: rec.name,
        pid: rec.pid || null,
        port: rec.port || null,
        dir: rec.dir || null,
        masters: rec.masters || [],
        // The worker card shows where its reward goes and which master is pinned.
        priority: rec.priority || null,
        rewardAddress: rec.rewardAddress || null,
        // The live --element-filter of a worker ("" / null means any element).
        elementFilter: rec.kind === 'worker'
            ? (workerFilterOf(rec) || null) : null,
        peers: rec.peers || [],
        args: rec.args || null,
        // Which system a worker computes now (null for masters and MACE).
        current: rec.kind === 'worker' ? readWorkerStatus(rec.pid) : null,
        alive: isAlive(rec.pid),
        adopted: Boolean(rec.adopted),
        external: Boolean(rec.external),
        startedAt: rec.startedAt || null,
        endedAt: rec.endedAt || null,
        exitCode: rec.exitCode,
        error: rec.error || null,
    };
}

let lastAdoptScan = 0;
const ADOPT_SCAN_MS = 5000;

/** Adopt roles that appeared after the panel started.
 *
 * `run.sh -d` starts the panel first and the roles right after it: at the
 * panel's own startup there is nothing to find in /proc yet, so the whole
 * `MASTER_PASSWORD=... run.sh` path used to be invisible and unstoppable from
 * the browser. The scan is cheap and rate-limited; it runs on every refresh of
 * the process list.
 */
function adoptNewProcesses(now = Date.now()) {
    if (now - lastAdoptScan < ADOPT_SCAN_MS) return 0;
    lastAdoptScan = now;
    let added = 0;
    for (const rec of scanKnownProcesses()) {
        if ([...processes.values()].some((r) => r.pid === rec.pid)) continue;
        processes.set(rec.id, rec);
        bumpCounter(rec.id);
        added += 1;
    }
    if (added) saveRegistry();
    return added;
}

function list() {
    adoptNewProcesses();
    // Only live processes: a record whose pid is gone (a restart of the panel
    // adopted it, then the master it described exited) used to stay in the
    // list for ever as a second card "master :8000 - stopped" next to the
    // running one. One process, one card.
    const out = [];
    for (const rec of processes.values()) {
        if (!isAlive(rec.pid)) continue;
        out.push(publicRecord(rec));
    }
    out.sort((a, b) => (a.startedAt || 0) - (b.startedAt || 0));
    return out;
}

/** Log slices: offset -> {offset, chunk}. */
function readLog(id, offset) {
    const rec = find(id);
    if (!rec) throw new Error('process not found');
    const file = rec.logFile || path.join(LOG_DIR, id + '.log');
    let stat;
    try {
        stat = fs.statSync(file);
    } catch (e) {
        return { offset: 0, chunk: '' };
    }
    let from = Number.isFinite(offset) && offset >= 0 ? offset : 0;
    if (from > stat.size) from = 0;
    let length = stat.size - from;
    const MAX = 256 * 1024;
    if (length > MAX) from = stat.size - MAX;
    length = stat.size - from;
    if (length <= 0) return { offset: stat.size, chunk: '' };

    const fd = fs.openSync(file, 'r');
    const buf = Buffer.alloc(length);
    fs.readSync(fd, buf, 0, length, from);
    fs.closeSync(fd);
    return { offset: stat.size, chunk: buf.toString('utf8') };
}

/** Results directories the panel knows: its processes + results*, . */
function knownResultsDirs() {
    const dirs = new Set();
    for (const rec of processes.values()) {
        if (rec.dir && fs.existsSync(rec.dir)) dirs.add(rec.dir);
    }
    try {
        for (const name of fs.readdirSync(ROOT)) {
            if (/^results/.test(name) && fs.statSync(path.join(ROOT, name)).isDirectory()) {
                dirs.add(path.join(ROOT, name));
            }
        }
    } catch (e) { /* no directory */ }
    return [...dirs].sort();
}

/** One JSON GET request (no dependencies, LAN only). */
const GET_JSON_MAX_BYTES = 2 * 1024 * 1024;

function getJson(url, timeoutMs = 1200) {
    return new Promise((resolve) => {
        let settled = false;
        const finish = (value) => {
            if (settled) return;
            settled = true;
            resolve(value);
        };
        const req = http.get(url, { timeout: timeoutMs }, (res) => {
            if (res.statusCode !== 200) {
                res.resume();
                finish(null);
                return;
            }
            let body = '';
            let bytes = 0;
            res.on('data', (c) => {
                bytes += c.length;
                if (bytes > GET_JSON_MAX_BYTES) {
                    res.destroy();
                    finish(null);
                    return;
                }
                if (!settled) body += c;
            });
            res.on('end', () => {
                try { finish(JSON.parse(body)); } catch (e) { finish(null); }
            });
            res.on('error', () => finish(null));
        });
        req.on('timeout', () => { req.destroy(); finish(null); });
        req.on('error', () => finish(null));
    });
}

/**
  * Masters launched outside the panel (for example from a terminal): found by ports.
  * A master is recognised by a /chain/height answer of the form {element, height, head_sha256}.
 */
async function discoverMasters(from = 8000, to = 8010) {
    const skip = new Set([...processes.values()]
        .filter((r) => r.kind === 'master' && isAlive(r.pid)).map((r) => r.port));
    const ports = [];
    for (let port = from; port <= to; port += 1) {
        if (!skip.has(port)) ports.push(port);
    }
    // in parallel: a sequential poll of 10 ports took ~10 s
    const found = await Promise.all(ports.map(async (port) => {
        const h = await getJson(`http://127.0.0.1:${port}/chain/height`);
        if (!h || typeof h.element !== 'string') return null;
        const [queue, peers] = await Promise.all([
            getJson(`http://127.0.0.1:${port}/queue-status`),
            getJson(`http://127.0.0.1:${port}/admin/peers`),
        ]);
        return {
            port,
            url: `http://127.0.0.1:${port}`,
            element: h.element,
            height: h.height,
            head: h.head_sha256,
            protocol: h.protocol || null,
            version: h.version || null,
            pending: queue ? queue.pending : null,
            active: queue ? queue.active : null,
            peers: peers ? (peers.peers || []) : [],
        };
    }));
    return found.filter(Boolean);
}

/** The freshest CP2K .out in the results directory (for the "Worker" tab).
 *  With opts.subdir only files under a path segment `<subdir>` are considered
 *  (the Master tab shows results/<element>/master_cp2k/*.out, not a worker run).
 *  Without subdir, opts.exclude (path segments such as "master_cp2k") keeps
 *  the master's verification output out of the worker log. */
function latestCp2kLog(dir, tailBytes = 64 * 1024, opts = {}) {
    const base = resolveDir(dir);
    if (!base) throw new Error('results directory not specified');
    const subdir = opts && opts.subdir
        ? '/' + String(opts.subdir).replace(/[^A-Za-z0-9_.-]/g, '') + '/'
        : '';
    const exclude = (!subdir && opts && Array.isArray(opts.exclude)
        ? opts.exclude : [])
        .map((s) => '/' + String(s).replace(/[^A-Za-z0-9_.-]/g, '') + '/')
        .filter((s) => s.length > 2);
    const files = [];
    const walk = (d, depth) => {
        if (depth > 3) return;
        let entries = [];
        try { entries = fs.readdirSync(d, { withFileTypes: true }); } catch (e) { return; }
        for (const e of entries) {
            const p = path.join(d, e.name);
            if (e.isDirectory()) {
                if (exclude.includes('/' + e.name + '/') && !subdir) continue;
                walk(p, depth + 1);
            } else if (e.name.endsWith('.out')) {
                const rel = '/' + path.relative(base, p).split(path.sep).join('/');
                if (subdir && !rel.includes(subdir)) continue;
                if (exclude.some((x) => rel.includes(x))) continue;
                try {
                    const st = fs.statSync(p);
                    files.push({ path: p, size: st.size, mtime: st.mtimeMs });
                } catch (err) { /* skip */ }
            }
        }
    };
    walk(base, 0);
    files.sort((a, b) => b.mtime - a.mtime);
    if (!files.length) return { file: null, content: '', files: [] };

    const newest = files[0];
    const from = Math.max(0, newest.size - tailBytes);
    const fd = fs.openSync(newest.path, 'r');
    const buf = Buffer.alloc(newest.size - from);
    fs.readSync(fd, buf, 0, buf.length, from);
    fs.closeSync(fd);

    return {
        file: path.relative(base, newest.path),
        size: newest.size,
        mtime: newest.mtime,
        truncated: from > 0,
        content: buf.toString('utf8'),
        files: files.slice(0, 20).map((f) => ({
            file: path.relative(base, f.path), size: f.size, mtime: f.mtime,
        })),
    };
}

restoreProcesses();

module.exports = {
    ROOT,
    list,
    adoptNewProcesses,
    guessLog,
    find,
    stop,
    startMaster,
    masterRunning,
    maceRunning,
    macePlan,
    maceFinal,
    maceSetPause,
    maceRetry,
    masterBusyText,
    readWorkerStatus,
    resetWorker,
    startWorker,
    restartWorker,
    workerFilterOf,
    startMace,
    readLog,
    knownResultsDirs,
    latestCp2kLog,
    discoverMasters,
    forgetAddresses,
    getJson,
    configuredMasterPort,
    pickPort,
    portFree,
    isAlive,
};
