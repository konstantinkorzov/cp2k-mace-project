'use strict';
/**
 * Elements for the panel. The source of truth is src/elements.json: symbol,
 * English name, atom diameter (metallic bond length), GTH pseudopotential and
 * valence. The same file is read by cp2k_runner (potentials and basis), so the
 * panel and CP2K cannot diverge.
 */
const fs = require('fs');
const path = require('path');

const cfgOverlay = require('./config_overlay');

const ELEMENTS_PATH = path.join(__dirname, '..', 'elements.json');

function loadElements() {
    const raw = JSON.parse(fs.readFileSync(ELEMENTS_PATH, 'utf8'));
    const list = [];
    const presets = {};
    for (const [symbol, d] of Object.entries(raw.elements || {})) {
        list.push({
            symbol,
            name: d.name || symbol,
            atom_diameter: d.atom_diameter,
            pseudopotential: d.pseudopotential,
            valence: d.valence,
        });
        presets[symbol] = {
            name: symbol,
            composition: { [symbol]: 1 },
            atom_diameter: d.atom_diameter,
        };
    }
    return { basis: raw.basis || '', list, presets };
}

const { basis: BASIS, list: ELEMENT_LIST, presets: ELEMENT_PRESETS } = loadElements();

function applyElementPreset(configPath, element, overlayPath) {
    const preset = ELEMENT_PRESETS[element];
    if (!preset) throw new Error(`unknown element: ${element}`);
    if (!overlayPath) throw new Error('applyElementPreset needs the overlay path');
    const baseDoc = cfgOverlay.readJson(configPath) || {};
    const over = cfgOverlay.readJson(overlayPath) || {};
    const prev = baseDoc.system;
    const baseSystem = (prev && typeof prev === 'object' && 'value' in prev) ? prev.value : prev;
    // The release default may already be this element: then no override.
    if (cfgOverlay.deepEqual(baseSystem, preset)) delete over.system;
    else over.system = preset;
    cfgOverlay.writeOverlay(overlayPath, over, path.dirname(overlayPath));
    return preset;
}

module.exports = { ELEMENTS_PATH, BASIS, ELEMENT_LIST, ELEMENT_PRESETS, applyElementPreset };
