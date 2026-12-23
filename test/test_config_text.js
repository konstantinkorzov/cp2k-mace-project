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
    const overlay = require('../src/webserver/config_overlay');
    const one = path.join(tmp, 'config.json');
    const over = path.join(tmp, 'config.local.json');
    fs.writeFileSync(one, raw, 'utf8');
    i18n.saveConfigLang('ru', one, over);
    const langText = fs.readFileSync(over, 'utf8');
    check('saveConfigLang writes only the overlay, not the tracked file',
        fs.readFileSync(one, 'utf8') === raw
        && JSON.parse(langText).language === 'ru'
        && configJsonText(JSON.parse(langText)) === langText,
        langText.slice(0, 200));
    i18n.saveConfigLang('en', one, over);
    check('returning the language to the release default drops the override',
        !('language' in JSON.parse(fs.readFileSync(over, 'utf8'))),
        fs.readFileSync(over, 'utf8'));

    const baseDoc = JSON.parse(raw);
    baseDoc.system = {
        value: { name: 'Fe', composition: { Fe: 1 }, atom_diameter: 2.48 },
        help: baseDoc.system && baseDoc.system.help,
    };
    const two = path.join(tmp, 'config2.json');
    const over2 = path.join(tmp, 'config2.local.json');
    fs.writeFileSync(two, JSON.stringify(baseDoc, null, 2) + '\n', 'utf8');
    presets.applyElementPreset(two, 'Cu', over2);
    const presetText = fs.readFileSync(over2, 'utf8');
    check('applyElementPreset writes the element to the overlay only',
        JSON.parse(presetText).system.name === 'Cu'
        && JSON.parse(fs.readFileSync(two, 'utf8')).system.value.name === 'Fe'
        && configJsonText(JSON.parse(presetText)) === presetText,
        presetText.slice(0, 200));
    const merged = overlay.loadConfigDoc(two, over2);
    check('the merged config shows the overlaid element and release help',
        merged.system.value.name === 'Cu'
        && merged.system.help === baseDoc.system.help, merged.system);
    const dif = overlay.overlayFromConfigDoc(baseDoc, merged);
    check('overlay diff keeps only the changed key',
        Object.keys(dif).length === 1 && dif.system.name === 'Cu', dif);
    check('worker overlay diff is sparse and merges back',
        overlay.deepEqual(
            overlay.overlayFromWorker({ cp2k: { a: 1, b: 2 }, x: 1 },
                { cp2k: { a: 9, b: 2 }, x: 1 }),
            { cp2k: { a: 9 } })
        && overlay.loadWorkerDoc(two, over2) !== null);
    const wbase = path.join(tmp, 'worker.json');
    const wover = path.join(tmp, 'worker.local.json');
    fs.writeFileSync(wbase, JSON.stringify({ cp2k: { omp: 0, t: 100 } }), 'utf8');
    fs.writeFileSync(wover, JSON.stringify({ cp2k: { t: 900 } }), 'utf8');
    const wm = overlay.loadWorkerDoc(wbase, wover);
    check('worker.json + overlay merges release keys with local values',
        wm.cp2k.omp === 0 && wm.cp2k.t === 900, wm);
} finally {
    fs.rmSync(tmp, { recursive: true, force: true });
}

console.log('');
console.log(`RESULT: ${failed ? 'FAIL' : 'PASS'} (${failed} failed)`);
process.exit(failed ? 1 : 0);
