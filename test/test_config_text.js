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

console.log('');
console.log(`RESULT: ${failed ? 'FAIL' : 'PASS'} (${failed} failed)`);
process.exit(failed ? 1 : 0);
