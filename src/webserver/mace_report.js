'use strict';

// The MACE report (`structures.html`) is written by mace_pipeline/run_mace.py
// into its output directory. The panel serves that one file so the operator can
// open it from the MACE tab instead of hunting for a path on the server.
//
// The path arrives from the browser, so it is resolved, not trusted:
//   * only the file name from mace_pipeline/config.json (`html_name`) is served,
//     and it must be a plain `*.html` name;
//   * the directory may be relative to the project root or absolute, but the
//     resolved base has to stay INSIDE the project (no ../escape, no /etc);
//   * the file is size-capped: the report embeds every structure, not a trace.
//
// Nothing here starts a process or reads chain data: it is a file resolver.

const fs = require('fs');
const path = require('path');

const MAX_BYTES = 64 * 1024 * 1024;
const NAME_RE = /^[A-Za-z0-9._-]{1,128}\.html$/;
const DEFAULT_NAME = 'structures.html';
const DEFAULT_OUT = '../mace_output';

function pipelineConfig(projectRoot) {
    try {
        const raw = fs.readFileSync(
            path.join(projectRoot, 'mace_pipeline', 'config.json'), 'utf8');
        const doc = JSON.parse(raw);
        return doc && typeof doc === 'object' ? doc : {};
    } catch (e) {
        return {};
    }
}

function reportName(projectRoot) {
    const cfg = pipelineConfig(projectRoot);
    const name = String(cfg.html_name || DEFAULT_NAME);
    // A substituted config must not turn the route into a file reader.
    return NAME_RE.test(name) && name !== '.' && name !== '..'
        ? name : DEFAULT_NAME;
}

function defaultDir(projectRoot) {
    const cfg = pipelineConfig(projectRoot);
    return path.resolve(projectRoot, 'mace_pipeline',
        String(cfg.output_dir || DEFAULT_OUT));
}

function inside(root, target) {
    const base = path.resolve(root);
    const full = path.resolve(target);
    return full === base || full.startsWith(base + path.sep);
}

function resolveReport(projectRoot, dir) {
    const root = path.resolve(projectRoot);
    const wanted = String(dir || '').trim();
    const base = wanted ? path.resolve(root, wanted) : defaultDir(root);
    if (!inside(root, base)) {
        return { ok: false, exists: false, error: 'output directory is outside the project' };
    }
    const file = path.join(base, reportName(root));
    let st;
    try {
        st = fs.statSync(file);
    } catch (e) {
        return { ok: false, exists: false, file, error: 'no report yet' };
    }
    if (!st.isFile()) {
        return { ok: false, exists: false, file, error: 'not a file' };
    }
    if (st.size > MAX_BYTES) {
        return { ok: false, exists: false, file, error: 'report is too large' };
    }
    return {
        ok: true, exists: true, file, size: st.size,
        mtime: st.mtime.toISOString(),
    };
}

function urlFor(dir) {
    const wanted = String(dir || '').trim();
    return '/mace/report' + (wanted ? '?dir=' + encodeURIComponent(wanted) : '');
}

module.exports = {
    MAX_BYTES, DEFAULT_NAME, inside, resolveReport, urlFor, reportName,
    defaultDir, pipelineConfig,
};
