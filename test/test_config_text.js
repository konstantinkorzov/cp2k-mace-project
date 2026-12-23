#!/usr/bin/env node
'use strict';

/**
 * Panel config writer keeps the tracked config.json byte-identical when the
 * settings did not change (canonical float spelling, 1e-05, trailing newline).
 *
 *   node test/test_config_text.js
 */

const fs = require('fs');
const path = require('path');
const { configJsonText } = require('../src/webserver/config_text');

const ROOT = path.join(__dirname, '..');
let failed = 0;
function check(name, cond, detail) {
    if (cond) {
        console.log('  PASS ' + name);
    } else {
        failed += 1;
        console.log('  FAIL ' + name + (detail ? ' - ' + detail : ''));
    }
}

console.log('--- config_text: canonical JSON for panel-saved settings ---');
const raw = fs.readFileSync(path.join(ROOT, 'src', 'config.json'), 'utf8');
const out = configJsonText(JSON.parse(raw));
check('round-trip of src/config.json is byte-identical', out === raw,
    'first diff at ' + [...raw].findIndex((c, i) => c !== out[i])
    + ' (len ' + raw.length + ' vs ' + out.length + ')');
check('round-trip keeps the trailing newline', out.endsWith('\n'));
const defaultPeers = JSON.parse(raw).peers && JSON.parse(raw).peers.value;
check('default config lists the public bootstrap peers',
    Array.isArray(defaultPeers)
    && defaultPeers.includes('http://94.249.197.247:8000')
    && defaultPeers.includes('http://5.175.217.57:8000'), defaultPeers);
const sample = {
    cp2k_profile: {
        value: {
            box_padding: 4, min_cell_size: 12, cell_max_factor: 4,
            dftd3_r_cutoff: 15, eps_scf: 1e-5, eps_default: 1e-10,
            ot_minimizer: 'DIIS',
        },
        help: 'h',
    },
};
const text = configJsonText(sample);
check('integer-valued float fields get .0',
    text.includes('"box_padding": 4.0')
    && text.includes('"min_cell_size": 12.0')
    && text.includes('"cell_max_factor": 4.0')
    && text.includes('"dftd3_r_cutoff": 15.0'), text);
check('eps_scf / eps_default keep the canonical spelling',
    text.includes('"eps_scf": 1e-05') && text.includes('"eps_default": 1e-10'),
    text);
check('parsed output has real float values',
    typeof JSON.parse(text).cp2k_profile.value.box_padding === 'number'
    && JSON.parse(text).cp2k_profile.value.box_padding === 4.0);
check('worker.json round-trip is byte-identical too',
    configJsonText(JSON.parse(fs.readFileSync(
        path.join(ROOT, 'src', 'worker.json'), 'utf8')))
    === fs.readFileSync(path.join(ROOT, 'src', 'worker.json'), 'utf8'));

// Every panel writer must keep the tracked spelling, not only onSaveConfig:
// the language switch and the element preset used plain JSON.stringify and
// corrupted src/config.json live on 2026-12-20.
const os = require('os');
const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'cfg-writers-'));
try {
    const i18n = require('../src/webserver/i18n');
    const presets = require('../src/webserver/presets');
    const one = path.join(tmp, 'config.json');
    fs.writeFileSync(one, raw, 'utf8');
    i18n.saveConfigLang('ru', one);
    const langText = fs.readFileSync(one, 'utf8');
    check('saveConfigLang keeps the canonical spelling',
        configJsonText(JSON.parse(langText)) === langText
        && JSON.parse(langText).language.value === 'ru',
        langText.slice(0, 200));
    const two = path.join(tmp, 'config2.json');
    fs.writeFileSync(two, raw, 'utf8');
    presets.applyElementPreset(two, 'Cu');
    const presetText = fs.readFileSync(two, 'utf8');
    check('applyElementPreset keeps the canonical spelling',
        configJsonText(JSON.parse(presetText)) === presetText
        && JSON.parse(presetText).system.value.name === 'Cu',
        presetText.slice(0, 200));
} finally {
    fs.rmSync(tmp, { recursive: true, force: true });
}

console.log('');
console.log(`RESULT: ${failed ? 'FAIL' : 'PASS'} (${failed} failed)`);
process.exit(failed ? 1 : 0);
