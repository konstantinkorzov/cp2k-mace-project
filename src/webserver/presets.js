'use strict';
/**
 * Elements for the panel. The source of truth is src/elements.json: symbol,
 * English name, atom diameter (metallic bond length), GTH pseudopotential and
 * valence. The same file is read by cp2k_runner (potentials and basis), so the
 * panel and CP2K cannot diverge.
 */
const fs = require('fs');
const path = require('path');

const { configJsonText } = require('./config_text');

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

function applyElementPreset(configPath, element) {
    const preset = ELEMENT_PRESETS[element];
    if (!preset) throw new Error(`unknown element: ${element}`);
    const raw = fs.readFileSync(configPath, 'utf8');
    const cfg = JSON.parse(raw);
    let owner = null;
    try { owner = fs.statSync(configPath); } catch (e) { owner = null; }
    const prev = cfg.system;
    const help = (prev && typeof prev === 'object' && prev.help) ? prev.help : '';
    cfg.system = { value: preset, help };
    // configJsonText keeps the tracked-file spelling canonical (profile floats
    // as 5.0 / 1e-05, trailing newline) - the same reason as in reqHandler.js
    // (found live 2026-12-20).
    const tmp = configPath + '.tmp';
    fs.writeFileSync(tmp, configJsonText(cfg), 'utf8');
    // the panel runs as root in the container while the project is a bind
    // mount owned by the user
    try { if (owner) fs.chownSync(tmp, owner.uid, owner.gid); } catch (e) { /* ignore */ }
    fs.renameSync(tmp, configPath);
    return preset;
}

module.exports = { ELEMENTS_PATH, BASIS, ELEMENT_LIST, ELEMENT_PRESETS, applyElementPreset };
