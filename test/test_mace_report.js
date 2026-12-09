#!/usr/bin/env node
'use strict';

/**
 * The MACE tab opens the generated report through the panel
 * (GET /mace/report?dir=...). The directory comes from the browser, so the
 * resolver must stay inside the project and serve exactly one file:
 * the `html_name` from mace_pipeline/config.json.
 *
 * No server, no MACE run: a temporary project directory is enough.
 *
 *   node test/test_mace_report.js
 */

const fs = require('fs');
const os = require('os');
const path = require('path');

const report = require('../src/webserver/mace_report.js');

let failed = 0;
function check(name, cond, detail) {
    if (cond) {
        console.log('  PASS ' + name);
    } else {
        failed += 1;
        console.log('  FAIL ' + name + (detail ? ' - ' + detail : ''));
    }
}

function makeProject(cfg, files) {
    const root = fs.mkdtempSync(path.join(os.tmpdir(), 'mace-report-'));
    fs.mkdirSync(path.join(root, 'mace_pipeline'), { recursive: true });
    if (cfg !== null) {
        fs.writeFileSync(path.join(root, 'mace_pipeline', 'config.json'),
            JSON.stringify(cfg || {}), 'utf8');
    }
    for (const [rel, text] of Object.entries(files || {})) {
        const full = path.join(root, rel);
        fs.mkdirSync(path.dirname(full), { recursive: true });
        fs.writeFileSync(full, text, 'utf8');
    }
    return root;
}

// --- 1. the default output directory (mace_output/structures.html) ---
let root = makeProject(
    { output_dir: '../mace_output', html_name: 'structures.html' },
    { 'mace_output/structures.html': '<html>report</html>' });
let found = report.resolveReport(root, '');
check('the report is found in the configured output directory',
    found.ok && found.exists, JSON.stringify(found));
check('the served file is structures.html',
    path.basename(found.file) === 'structures.html', found.file);
check('a relative output directory works',
    report.resolveReport(root, 'mace_output').exists === true);
check('an absolute directory inside the project works',
    report.resolveReport(root, path.join(root, 'mace_output')).exists === true);
check('the URL keeps the directory',
    report.urlFor('mace_output') === '/mace/report?dir=mace_output',
    report.urlFor('mace_output'));
check('the URL is empty without a directory',
    report.urlFor('') === '/mace/report');

// --- 2. the path stays inside the project ---
check('a ../escape is refused',
    report.resolveReport(root, '../elsewhere').ok === false,
    JSON.stringify(report.resolveReport(root, '../elsewhere')));
check('an absolute directory outside the project is refused',
    report.resolveReport(root, os.tmpdir()).ok === false);
check('a deep ../escape is refused',
    report.resolveReport(root, 'mace_output/../../..').ok === false);

// --- 3. a missing report is a clean "not yet", not an error ---
root = makeProject({ output_dir: '../mace_output' }, {});
found = report.resolveReport(root, '');
check('a missing report says so',
    found.ok === false && found.exists === false && found.error === 'no report yet',
    JSON.stringify(found));

// --- 4. a substituted config cannot turn the route into a file reader ---
root = makeProject(
    { output_dir: '../mace_output', html_name: '../../etc/passwd' },
    { 'mace_output/structures.html': '<html>ok</html>' });
check('a traversal in html_name falls back to structures.html',
    report.reportName(root) === 'structures.html', report.reportName(root));
check('and the fallback file is what is served',
    report.resolveReport(root, '').ok === true);

root = makeProject({ output_dir: '../../outside' }, {});
check('an output directory outside the project in the config is refused',
    report.resolveReport(root, '').ok === false);

// --- 5. a config-less project uses the built-in default ---
root = makeProject(null, { 'mace_output/structures.html': 'x' });
check('without config.json the default name is structures.html',
    report.reportName(root) === 'structures.html');
check('without config.json the default directory is mace_output',
    path.basename(report.defaultDir(root)) === 'mace_output',
    report.defaultDir(root));
check('and the report is still found', report.resolveReport(root, '').ok === true);

// --- 6. only a regular file is served ---
root = makeProject({ output_dir: '../mace_output' }, {});
fs.mkdirSync(path.join(root, 'mace_output', 'structures.html'),
    { recursive: true });
check('a directory named structures.html is not served',
    report.resolveReport(root, '').exists === false);

console.log(failed ? 'FAILED (' + failed + ')' : 'OK');
process.exit(failed ? 1 : 0);
