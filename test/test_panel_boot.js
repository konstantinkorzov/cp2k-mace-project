#!/usr/bin/env node
'use strict';

/**
 * The panel page must BOOT, and its main forms must render.
 *
 * Why: a listener attached to `#wal-content` - an element the wallet tab builds
 * later - threw at load time and killed every function defined after it: the
 * Wallet tab came up empty, and the Settings blocks (loadConfigForm /
 * renderConfig) stopped existing, so "open the block to read" never turned into
 * fields. Nothing pointed at the cause.
 *
 * The page is rendered for real, the inline script runs against a small DOM
 * stub (an element that is neither in the markup nor assigned through
 * `innerHTML` is null, as in a browser), then the two config forms are loaded
 * with the payloads the server really returns.
 *
 *   node test/test_panel_boot.js
 */

const fs = require('fs');
const path = require('path');

const ROOT = path.join(__dirname, '..');
const ejs = require('ejs');

let failed = 0;

function check(name, cond, detail) {
    if (cond) {
        console.log('  PASS ' + name);
    } else {
        failed += 1;
        console.log('  FAIL ' + name + (detail ? ' - ' + detail : ''));
    }
}

function idList(html) {
    const out = [];
    for (const m of html.matchAll(/\sid="([^"]+)"/g)) out.push(m[1]);
    return out;
}

// A small DOM: elements are memoized by id, `innerHTML` registers the ids the
// script puts into the page (that is how the wallet tab and the config form
// appear at runtime).
function makeDom(markup) {
    const known = new Set(idList(markup));
    const nodes = new Map();

    function element(id) {
        const key = String(id || '');
        if (key && nodes.has(key)) return nodes.get(key);
        const node = {
            id: key,
            addEventListener() {},
            removeEventListener() {},
            classList: { add() {}, remove() {}, toggle() {}, contains: () => false },
            dataset: {},
            style: {},
            value: '',
            checked: true,
            hidden: false,
            disabled: false,
            textContent: '',
            querySelector: () => element(''),
            querySelectorAll: () => [],
            focus() {},
            select() {},
            setSelectionRange() {},
            appendChild() {},
            removeChild() {},
            remove() {},
            closest: () => null,
            scrollIntoView() {},
            click() {},
        };
        let inner = '';
        Object.defineProperty(node, 'innerHTML', {
            get: () => inner,
            set: (value) => {
                inner = String(value == null ? '' : value);
                for (const found of idList(inner)) known.add(found);
            },
        });
        if (key) nodes.set(key, node);
        return node;
    }

    const document = {
        getElementById: (id) => (known.has(String(id)) ? element(String(id)) : null),
        querySelector: (sel) => {
            const s = String(sel || '');
            if (s.startsWith('#')) return document.getElementById(s.slice(1));
            return null;
        },
        querySelectorAll: () => [],
        createElement: () => element(''),
        addEventListener() {},
        body: element('body'),
    };
    return { document, element, known };
}

function boot(html, { config, hardware, workerConfig } = {}) {
    const markup = html.replace(/<script[\s\S]*?<\/script>/g, '');
    const { document } = makeDom(markup);
    const errors = [];

    const scripts = [...html.matchAll(/<script(?![^>]*\bsrc=)[^>]*>([\s\S]*?)<\/script>/g)]
        .map((m) => m[1]);
    if (!scripts.length) return { ok: false, document, errors: ['no inline script'] };

    const fetchStub = (url) => {
        const u = String(url);
        let body = { ok: false };
        if (u.includes('/api/worker/config')) body = workerConfig || { ok: false };
        else if (u.includes('/api/hardware')) body = hardware || { ok: false };
        else if (u.includes('/api/config')) body = config || { ok: false };
        return Promise.resolve({ status: 200, json: async () => body });
    };
    const location = { href: '', reload() {} };
    const window = { isSecureContext: false, location, addEventListener() {} };
    const noop = () => 0;

    const run = (code) => new Function(
        'document', 'window', 'localStorage', 'fetch', 'setTimeout', 'setInterval',
        'location', 'navigator', 'Money', 'VerifyBar', 'alert', 'confirm', 'prompt',
        code + '\n;window.__boot = { loadConfigForm, renderConfig, applyRunLocks,'
        + ' renderWorkers, renderForks, logAtBottom, logIsFollowing,'
        + ' setLogFollowing, logFollowBottom, replaceLogContent, resetLogPane,'
        + ' loadWorkerForm, renderWorkerForm, workerWithDefaults,'
        + ' mergeWorkerPreset, workerBinary, workerPresetLauncher };')(
        document, window,
        { getItem: () => null, setItem() {}, removeItem() {} }, fetchStub,
        noop, noop, location, { clipboard: null },
        require(path.join(ROOT, 'src', 'webserver', 'static_pages', 'money.js')),
        require(path.join(ROOT, 'src', 'webserver', 'static_pages', 'verifybar.js')),
        () => {}, () => false, () => null);

    scripts.forEach((code) => {
        const js = code.replace(/<%[-=][\s\S]*?%>/g, 'null');
        try {
            run(js);
        } catch (e) {
            errors.push(String((e && e.stack) || e).split('\n').slice(0, 4).join(' | '));
        }
    });
    return { ok: errors.length === 0, document, window, errors };
}

function main() {
    const file = path.join(ROOT, 'src', 'webserver', 'views', 'pages', 'index.ejs');
    // The shape /api/config returns: {ok, config:{key:{value, help}}}.
    const raw = JSON.parse(fs.readFileSync(
        path.join(ROOT, 'src', 'config.json'), 'utf8'));
    const wrapped = {};
    for (const [key, value] of Object.entries(raw)) {
        wrapped[key] = { value, help: '' };
    }
    const configPayload = { ok: true, config: wrapped };
    const workerPayload = {
        ok: true,
        config: JSON.parse(fs.readFileSync(
            path.join(ROOT, 'src', 'worker.json'), 'utf8')),
    };
    const hardwarePayload = {
        ok: true, preset: 'desktop', cores: 6, ram_gb: 16, gpu: false,
        cluster: false, scheduler: '',
    };
    console.log('--- the page boots with the DOM the template renders');
    ejs.renderFile(file, { lang: 'en', T: (s) => s, i18n: {} }, {}, (err, html) => {
        if (err) {
            check('the template renders', false, err.message);
            process.exit(1);
        }
        check('the template renders', true);
        const good = boot(html, { config: configPayload,
            hardware: hardwarePayload, workerConfig: workerPayload });
        check('the inline script runs to the end', good.ok, good.errors[0]);

        const markup = html.replace(/<script[\s\S]*?<\/script>/g, '');
        const markupIds = new Set(idList(markup));
        for (const id of ['cp2k-refresh', 'btn-forks', 'btn-update', 'update-modal',
                          'master-list', 'worker-list', 'w-master-checks',
                          'cfg-master', 'cfg-worker', 'btn-mace-start',
                          'btn-mace-stop', 'mace-final-dft',
                          'm-cp2k-dir', 'm-cp2k-refresh', 'm-cp2k-file',
                          'm-cp2k-log', 'w-element-filter',
                          'exq', 'ex-search', 'ex-status', 'ex-result',
                          'ex-recent', 'ex-chain',
                          'workers-modal', 'workers-info', 'workers-close',
                          'wk-hint']) {
            check('the markup has #' + id, markupIds.has(id), id);
        }
        check('the wallet tab is not in the markup',
            !markupIds.has('wal-content'), 'wal-content found in the markup');
        check('the registered workers count is clickable',
            /button class="link-btn" data-workers-port=/.test(html)
            && html.includes('showWorkersModal'));
        check('the final DFT checkbox is checked by default',
            /id="mace-final-dft"[^>]*\bchecked\b/.test(markup), 'not checked');
        const reqSrc = fs.readFileSync(
            path.join(ROOT, 'src', 'webserver', 'reqHandler.js'), 'utf8');
        check('the panel exposes /api/worker/reset',
            reqSrc.includes("'/api/worker/reset'"));
        check('the panel passes the registered workers list to the page',
            reqSrc.includes('workersList'));
        check('the panel exposes the master CP2K log endpoint',
            reqSrc.includes("'/api/master/cp2k/log'"));
        check('the worker CP2K log excludes the master verification logs',
            /latestCp2kLog\(dir, tail, \{ exclude: \['master_cp2k'\] \}\)/
                .test(reqSrc));
        check('the worker CP2K card has its own title',
            html.includes('Worker CP2K log') || html.includes('CP2K лог воркера'));
        check('the panel exposes /api/explorer/search',
            reqSrc.includes("'/api/explorer/search'"));
        check('the explorer calls the API with the query',
            html.includes("api('/api/explorer/search'"));
        check('the panel exposes /api/explorer/recent',
            reqSrc.includes("'/api/explorer/recent'"));
        check('the explorer loads the recent blocks under the search bar',
            html.includes("api('/api/explorer/recent'")
            && html.includes('id="ex-recent"')
            && /class="ex-row"[^>]*data-exq=/.test(html),
            'recent table missing');
        check('the panel exposes /api/explorer/chains',
            reqSrc.includes("'/api/explorer/chains'"));
        check('the explorer has a chain selector like the wallet',
            html.includes("api('/api/explorer/chains')")
            && html.includes('id="ex-chain"'));
        check('explorer recent and search send the selected chain',
            html.includes("{ query: q, element }")
            && /api\('\/api\/explorer\/recent', \{[\s\S]{0,120}element/
                .test(html));
        check('the panel passes explorer masters to the refresh route',
            reqSrc.includes('function explorerMasterList')
            && reqSrc.includes("app.post('/api/explorer/chains'")
            && reqSrc.includes("'/api/explorer/refresh'"));
        check('the explorer shows the snapshot first and polls while open',
            /refreshExplorerChains\(\);\s*await explorerRecent\(\);/
                .test(html)
            && /activeTab === 'explorer'\) explorerRefreshAll\(\);/
                .test(html)
            && reqSrc.includes('function explorerKnownMasters'));
        check('the explorer shows a staged progress bar with percent',
            html.includes('id="ex-progress"')
            && html.includes('id="ex-progress-fill"')
            && html.includes('id="ex-progress-pct"')
            && html.includes('ex-progress-bar')
            && html.includes('function explorerRefreshAll'));
        check('the panel exposes the background refresh with spawn',
            reqSrc.includes("app.post('/api/explorer/refresh'")
            && reqSrc.includes("app.get('/api/explorer/refresh'")
            && reqSrc.includes('onExplorerRefreshStatus')
            && reqSrc.includes('spawn('));
        check('the panel forces a GitHub update check on page load',
            /checkUpdate\(true\)\;/.test(html)
            && html.includes("?force=1&t=") && !/setTimeout\(checkUpdate/.test(html));
        check('the update check endpoint accepts force',
            reqSrc.includes('update.check(force)')
            && reqSrc.includes("req.query.force"));
        check('the worker card has the Reset task button',
            html.includes('data-reset=') && html.includes("t('Reset task')"));
        check('the worker tab has the element filter select',
            markupIds.has('w-element-filter'));
        check('the element filter hint is shown in the Worker tab',
            /Element filter/.test(markup)
            && /takes only templates of this element/.test(markup),
            'hint missing');
        check('the worker start sends the element filter',
            /elementFilter\s*:/.test(html), 'elementFilter not in start call');
        check('the panel passes elementFilter to the worker process',
            reqSrc.includes('elementFilter: body.elementFilter'));
        check('the panel exposes /api/worker/restart',
            reqSrc.includes("'/api/worker/restart'"));
        check('the worker filter shows the live process and restarts on change',
            html.includes('syncWorkerFilterFromRunning')
            && html.includes("api('/api/worker/restart'")
            && html.includes('Restart the worker with the new element filter?')
            && /confirm\(t\('Restart the worker with the new element filter\?/.test(html),
            'filter sync/restart missing');
        const procsSrc = fs.readFileSync(
            path.join(ROOT, 'src', 'webserver', 'procs.js'), 'utf8');
        check('the worker process gets --element-filter',
            procsSrc.includes("'--element-filter'"));

        // The Settings blocks: the form is loaded when the <details> opens; with
        // the crashed script the function did not exist and the block stayed at
        // "open the block to read".
        const t = good.window.__boot;
        check('loadConfigForm exists after boot', t
            && typeof t.loadConfigForm === 'function');

        // One master per panel: while it runs, Element, Port, Start and the
        // Settings block are closed - the panel would refuse a second start.
        t.applyRunLocks({ master: true, masterPort: 8000, worker: false });
        const locked = (id) => good.document.getElementById(id).disabled === true;
        check('a running master locks Element', locked('m-element'));
        check('a running master locks Port', locked('m-port'));
        check('a running master locks the Start button', locked('btn-master-start'));
        check('a running master locks Settings save', locked('cfg-master-save'));
        check('a running master closes the Settings block',
            good.document.getElementById('cfg-master-box').open === false);
        check('the lock names the port',
            /8000/.test(good.document.getElementById('m-lock').textContent),
            JSON.stringify(good.document.getElementById('m-lock').textContent));
        t.applyRunLocks({ master: false, masterPort: null, worker: false });
        check('with no master the launch fields are usable again',
            !locked('m-element') && !locked('m-port') && !locked('btn-master-start')
            && !locked('cfg-master-save'));

        // One MACE pipeline at a time: while it runs, Start is disabled and
        // Stop appears; the server refuses a second start as well.
        t.applyRunLocks({ master: false, masterPort: null, worker: false, mace: true });
        const maceStop = good.document.getElementById('btn-mace-stop');
        check('a running MACE disables Start', locked('btn-mace-start'));
        check('a running MACE locks the launch fields', locked('mace-element')
            && locked('mace-model') && locked('mace-out')
            && locked('mace-final-dft'));
        check('a running MACE shows the Stop button',
            maceStop.hidden === false && maceStop.disabled === false);
        t.applyRunLocks({ master: false, masterPort: null, worker: false, mace: false });
        check('with no MACE Start is available and Stop is hidden',
            !locked('btn-mace-start') && maceStop.hidden === true
            && maceStop.disabled === true && !locked('mace-final-dft'));

        // The worker card names the element the worker computes: the panel gets
        // it from the worker's own status file (readWorkerStatus in procs.js).
        t.renderWorkers([{ id: 'w1', name: 'worker1', alive: true,
            current: { state: 'working', element: 'Cu', n_atoms: 5,
                       struct_id: 't00042',
                       master: 'http://203.0.113.7:8000' } }]);
        let whtml = good.document.getElementById('worker-list').innerHTML;
        check('the worker card names the element it is computing',
            /Cu/.test(whtml), whtml.slice(0, 160));
        check('the task shows the master address, not the template hash',
            /203\.0\.113\.7:8000/.test(whtml)
            && !/t00042/.test(whtml), whtml.slice(0, 260));
        t.renderWorkers([{ id: 'w2', name: 'worker2', alive: true,
            current: { state: 'idle', last_element: 'Au' } }]);
        whtml = good.document.getElementById('worker-list').innerHTML;
        check('an idle worker says so and keeps the last element',
            /Au/.test(whtml), whtml.slice(0, 160));
        t.renderWorkers([{ id: 'w3', name: 'worker3', alive: true }]);
        whtml = good.document.getElementById('worker-list').innerHTML;
        check('a worker without a status file still gets its card',
            /worker3/.test(whtml), whtml.slice(0, 120));

        // Competing branches: the longer branch being verified and the saved
        // verified branch are visible without opening an advanced dialog.
        t.renderForks({
            height: 42,
            branches: [{ status: 'verifying', heavier: true, tip_seq: 60,
                verify_done: 12, verify_total: 30, work: 500, ancestor: 30,
                peer: 'http://p:8000', first_seen: 1700000000, reason: '' }],
            rollback: { old_height: 42, ancestor: 30, peer: 'http://old:8000' }
        });
        const fhtml = good.document.getElementById('forks-box').innerHTML;
        check('the competing branch shows live tail verification progress',
            /verifying/.test(fhtml) && /12/.test(fhtml) && /30/.test(fhtml),
            fhtml.slice(0, 200));
        check('the saved verified branch is shown for rollback',
            /saved verified branch/.test(fhtml) && /42/.test(fhtml),
            fhtml.slice(0, 200));
        t.renderForks({ height: 42, branches: [], rollback: null });
        check('no competing branches shows the empty state',
            /No competing branches/.test(
                good.document.getElementById('forks-box').innerHTML));

        // Log panes follow the tail only while the reader is at the bottom.
        const logPane = (height, client) => {
            let text = '';
            const node = { scrollTop: 0, scrollHeight: height, clientHeight: client,
                dataset: {}, _on: {},
                addEventListener(type, fn) { this._on[type] = fn; } };
            Object.defineProperty(node, 'textContent', {
                get: () => text,
                set: (v) => { text = String(v); node.scrollTop = 0; },
            });
            return node;
        };
        const pane = logPane(1000, 200);
        t.setLogFollowing(pane, true);
        t.logFollowBottom(pane);
        check('a live log follows its tail at the bottom',
            pane.scrollTop === 1000, pane.scrollTop);
        pane.scrollTop = 120;             // the reader scrolls up
        pane._on.scroll();
        check('scrolling up pauses auto-scroll',
            t.logIsFollowing(pane) === false);
        pane.scrollHeight = 1100;
        t.logFollowBottom(pane);
        check('new lines do not move a paused log view',
            pane.scrollTop === 120, pane.scrollTop);
        t.replaceLogContent(pane, 'new content');
        check('replacing the cp2k log keeps the paused position',
            t.logIsFollowing(pane) === false && pane.scrollTop === 120,
            pane.scrollTop);
        pane.scrollTop = pane.scrollHeight - pane.clientHeight;
        pane._on.scroll();
        check('scrolling back to the bottom resumes following',
            t.logIsFollowing(pane) === true);
        pane.scrollHeight = 1300;
        t.logFollowBottom(pane);
        check('following scrolls to the new tail again',
            pane.scrollTop === 1300, pane.scrollTop);
        t.resetLogPane(pane);
        check('switching to another log resets following to on',
            t.logIsFollowing(pane) === true && pane.textContent === '');
        // Worker hardware preset: auto-detected node, CPU threads and the
        // launcher choice map to worker.json fields (not only the master's).
        const wcfg = t.workerWithDefaults({ cp2k: { command: 'cp2k' } });
        check('worker defaults include launcher, threads and restart dump',
            wcfg.cp2k.launcher === 'auto' && wcfg.cp2k.omp_threads === 0
            && wcfg.cp2k.restart_each_scf === 10, JSON.stringify(wcfg.cp2k));
        t.mergeWorkerPreset(wcfg, 'cluster', 'cluster', { scheduler: 'slurm' });
        check('the cluster preset picks srun on a SLURM node',
            wcfg.cp2k.launcher === 'srun' && wcfg.cp2k.preset === 'cluster'
            && wcfg.cp2k.mpi_ranks === 1 && wcfg.cp2k.omp_threads === 0,
            JSON.stringify(wcfg.cp2k));
        t.mergeWorkerPreset(wcfg, 'desktop', 'desktop', { scheduler: 'slurm' });
        check('a non-cluster preset goes back to the direct launcher',
            wcfg.cp2k.launcher === 'auto' && wcfg.cp2k.preset === 'desktop',
            JSON.stringify(wcfg.cp2k));
        const clusterBox = t.workerWithDefaults({
            cp2k: { command: 'srun -n 1 --cpus-per-task 6 cp2k.psmp' },
        });
        t.mergeWorkerPreset(clusterBox, 'cluster', 'cluster', { scheduler: '' });
        check('many cores without a scheduler keep the direct launcher',
            clusterBox.cp2k.launcher === 'auto'
            && clusterBox.cp2k.command === 'cp2k.psmp',
            JSON.stringify(clusterBox.cp2k));
        check('the binary is extracted from a launcher command',
            t.workerBinary('srun -n 1 --cpus-per-task 6 cp2k.psmp')
            === 'cp2k.psmp'
            && t.workerBinary('/opt/cp2k/bin/cp2k') === '/opt/cp2k/bin/cp2k');
        const loadMaster = t.loadConfigForm('master').then(() => {
            const box = good.document.getElementById('cfg-master');
            const fields = ((box && box.innerHTML) || '').match(/data-key=/g) || [];
            check('the master settings render fields', fields.length > 0,
                fields.length + ' fields');
            check('trusted masters render as a hosts list field',
                /data-key="trusted_masters"[^>]*data-type="hosts"/.test(
                    (box && box.innerHTML) || ''));
            const masterHtml = (box && box.innerHTML) || '';
            for (const hidden of ['cp2k_profile', 'template_geometry_version',
                'enable_templates', 'auto_snapshot', 'dim_policy',
                'system.composition', 'system.name', 'port',
                'language', 'peers']) {
                check('master settings hide internal field ' + hidden,
                    !masterHtml.includes(`data-key="${hidden}"`));
            }
            check('operator fields remain: trusted masters, timeouts',
                ['trusted_masters', 'verbose_cp2k',
                 'cp2k_timeout_sec', 'task_timeout_sec']
                    .every((k) => masterHtml.includes(`data-key="${k}"`)),
                masterHtml.slice(0, 300));
        });
        const loadWorker = t.loadWorkerForm().then(() => {
            const wbox = good.document.getElementById('cfg-worker');
            const whtml = (wbox && wbox.innerHTML) || '';
            const fields = whtml.match(/data-wkey=/g) || [];
            check('the worker settings render fields', fields.length > 0,
                fields.length + ' fields');
            check('the worker hardware block is rendered',
                whtml.includes('id="worker-preset"')
                && whtml.includes('id="worker-preset-apply"')
                && /Detected:/.test(whtml), whtml.slice(0, 300));
            check('the worker form exposes CPU threads, launcher and restart dump',
                whtml.includes('data-wkey="cp2k.omp_threads"')
                && whtml.includes('data-wkey="cp2k.launcher"')
                && whtml.includes('data-wkey="cp2k.restart_each_scf"')
                && whtml.includes('data-wkey="cp2k.command"'),
                whtml.slice(0, 500));
        });
        Promise.all([loadMaster, loadWorker]).then(() => {
            check('the wallet tab was built by the script',
                good.document.getElementById('wal-content') !== null
                && good.document.getElementById('wal-open') !== null);
            check('the wallet tab offers phrase import and recovery',
                good.document.getElementById('wal-import') !== null
                && good.document.getElementById('wal-import-phrase') !== null
                && good.document.getElementById('wal-recovery') !== null);

            // Sensitivity: the OLD listener form must be caught, or this test
            // cannot see the bug it exists for.
            const broken = html.replace(
                "document.addEventListener('click', async (ev) => {",
                "$('#wal-content').addEventListener('click', async (ev) => {");
            check('the replacement really changed the page', broken !== html);
            check('the old wallet listener is caught', !boot(broken).ok,
                'the boot with the old listener reported no error');

            console.log(failed ? '\nRESULT: FAIL ' + failed : '\nRESULT: PASS');
            process.exit(failed ? 1 : 0);
        }).catch((e) => {
            check('the settings forms load', false, String(e));
            process.exit(1);
        });
    });
}

main();
