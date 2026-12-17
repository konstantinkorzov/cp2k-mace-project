'use strict';

/**
 * Canonical JSON text of the panel-managed config files.
 *
 * The panel edits src/config.json and src/worker.json (tracked files). JSON.parse
 * followed by JSON.stringify loses two distinctions the repository spelling
 * cares about: an integer-valued float field comes out as `4` instead of `4.0`
 * (the consensus profile compares exact types) and 1e-05 comes out as 0.00001.
 * Keep those canonical, and keep the trailing newline of the tracked file.
 */

const FLOAT_KEYS = [
    'box_padding', 'min_cell_size', 'cell_max_factor', 'dftd3_r_cutoff',
    'ot_energy_gap', 'smear_temperature', 'mix_alpha', 'mix_beta',
];

function configJsonText(doc) {
    let text = JSON.stringify(doc, null, 2);
    for (const key of FLOAT_KEYS) {
        const re = new RegExp(`("${key}": )(-?\\d+)([,}\\n])`, 'g');
        text = text.replace(re, (m, head, num, tail) => head + num + '.0' + tail);
    }
    text = text.replace(/("eps_scf": )0\.00001([,}\n])/g,
        (m, head, tail) => head + '1e-05' + tail);
    text = text.replace(/("eps_default": )0\.0000000001([,}\n])/g,
        (m, head, tail) => head + '1e-10' + tail);
    return text.endsWith('\n') ? text : text + '\n';
}

module.exports = { configJsonText, FLOAT_KEYS };
