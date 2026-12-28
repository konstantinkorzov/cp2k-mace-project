#!/usr/bin/env node
'use strict';

/**
 * Two-day unreachable addresses: the panel address book TTL, the cleanup of
 * every saved list, and hiding from the master/worker trust lists.
 *
 *   node test/test_master_cleanup.js
 */

const fs = require('fs');
const os = require('os');
const path = require('path');

const ROOT = path.join(__dirname, '..');
const cleanup = require(path.join(ROOT, 'src', 'webserver', 'master_cleanup.js'));
const book = require(path.join(ROOT, 'src', 'webserver', 'known_masters.js'));

let failed = 0;
function check(name, cond, detail) {
    if (cond) console.log('  PASS ' + name);
    else {
        failed += 1;
        console.log('  FAIL ' + name + (detail ? ' - ' + detail : ''));
    }
}
const DEAD = 'http://213.189.219.243:8000';
const ALIVE = 'http://94.249.197.247:8000';
const write = (file, data) => {
    fs.mkdirSync(path.dirname(file), { recursive: true });
    fs.writeFileSync(file, JSON.stringify(data, null, 2) + '\n');
};
const read = (file) => JSON.parse(fs.readFileSync(file, 'utf8'));

function main() {
    console.log('--- 1. the address book forgets after two days ---');
    check('MAX_AGE_SEC is two days', book.MAX_AGE_SEC === 2 * 24 * 3600,
        book.MAX_AGE_SEC);
    const now = 10 * 24 * 3600 * 1000;
    const base = {
        [DEAD]: { last_seen: now / 1000 - 2 * 24 * 3600 - 10, source: 'config.json' },
        [ALIVE]: { last_seen: now / 1000 - 3600, source: 'config.json' },
    };
    check('an address silent for more than two days is stale',
        book.stale(base, now).includes(DEAD) && !book.stale(base, now).includes(ALIVE),
        book.stale(base, now));
    const gone = book.evict(base, now);
    check('evict drops the stale entry and keeps the live one',
        !gone[DEAD] && Boolean(gone[ALIVE]), gone);
    const dead = { [DEAD]: { last_seen: 1000, down_since: 1000, height: 5, source: '' } };
    check('a never-answered address starts its downtime at first probe',
        book.unreachableSince(dead[DEAD]) === 1000);
    const m = book.merge({}, { [DEAD]: { ok: false, height: null, source: 'master peer' } }, now);
    check('merge records down_since for an unreachable address',
        m[DEAD].down_since === Math.floor(now / 1000) && m[DEAD].last_seen === 0, m[DEAD]);
    const m2 = book.merge(m, { [DEAD]: { ok: true, height: 9, source: 'master peer' } }, now + 1000);
    const localBook = { 'http://127.0.0.1:8000': { last_seen: 1, source: 'this panel' } };
    check('a loopback master is never stale or evicted',
        book.stale(localBook, now).length === 0
        && Object.keys(book.evict(localBook, now)).length === 1, book.evict(localBook, now));
    check('a live answer clears down_since and refreshes last_seen',
        m2[DEAD].down_since === 0 && m2[DEAD].height === 9
        && m2[DEAD].last_seen === Math.floor((now + 1000) / 1000), m2[DEAD]);

    console.log('--- 2. forget removes the host from every setting ---');
    const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'mc_'));
    const results = path.join(tmp, 'results');
    const cfgPath = path.join(tmp, 'src', 'config.json');
    const overlay = path.join(results, 'config.local.json');
    write(cfgPath, {
        peers: { value: [DEAD, ALIVE], help: 'x' },
        trusted_masters: { value: ['213.189.219.243', '94.249.197.247'], help: 'x' },
        language: { value: 'ru', help: 'x' },
    });
    write(overlay, {});
    write(path.join(results, 'peers.json'), [DEAD, ALIVE]);
    write(path.join(results, 'peers_candidates.json'), [DEAD, ALIVE]);
    write(path.join(results, 'master_trust.json'),
        { [DEAD]: 'a', 'http://213.189.219.243:9000': 'p', [ALIVE]: 'b' });
    write(path.join(results, 'worker_trust.json'), { [DEAD]: 'a', [ALIVE]: 'b' });
    write(path.join(results, 'panel_masters.json'), {
        version: 1, masters: { [DEAD]: { last_seen: 1 }, [ALIVE]: { last_seen: 2 } } });
    write(path.join(results, 'panel_processes.json'), [
        { id: 'worker-2', masters: [DEAD, ALIVE], peers: [DEAD] },
        { id: 'master-1', masters: [], peers: [ALIVE] },
    ]);
    write(path.join(results, 'peer_downtime.json'), { [DEAD]: 100, [ALIVE]: 200 });

    const res = cleanup.forget(DEAD, {
        root: tmp, resultsRoot: results, configPath: cfgPath, overlayPath: overlay });
    check('the host is reported', res.hosts.includes('213.189.219.243'), res);
    check('peers.json loses it',
        JSON.stringify(read(path.join(results, 'peers.json'))) === JSON.stringify([ALIVE]));
    check('peers_candidates.json loses it',
        JSON.stringify(read(path.join(results, 'peers_candidates.json'))) === JSON.stringify([ALIVE]));
    const mt = read(path.join(results, 'master_trust.json'));
    check('master_trust.json loses only the dead endpoint (port stays)',
        !mt[DEAD] && mt['http://213.189.219.243:9000'] === 'p'
        && mt[ALIVE] === 'b', mt);
    const wt = read(path.join(results, 'worker_trust.json'));
    check('worker_trust.json loses the pin',
        !wt[DEAD] && wt[ALIVE] === 'b', wt);
    const pm = read(path.join(results, 'panel_masters.json'));
    check('panel_masters.json loses the dead entry',
        !pm.masters[DEAD] && Boolean(pm.masters[ALIVE]), pm);
    const procs = read(path.join(results, 'panel_processes.json'));
    check('panel_processes.json loses it from the worker',
        JSON.stringify(procs[0].masters) === JSON.stringify([ALIVE])
        && procs[0].peers.length === 0 && procs[1].peers[0] === ALIVE, procs);
    const down = read(path.join(results, 'peer_downtime.json'));
    check('peer_downtime.json loses it',
        !(DEAD in down) && down[ALIVE] === 200, down);
    const over = read(overlay);
    check('the overlay removes the dead peer from peers',
        JSON.stringify(over.peers) === JSON.stringify([ALIVE]), over);
    check('the overlay removes the dead host from trusted_masters',
        JSON.stringify(over.trusted_masters) === JSON.stringify(['94.249.197.247']), over);
    const baseNow = read(cfgPath);
    check('the tracked base config is never rewritten',
        baseNow.peers.value.includes(DEAD)
        && baseNow.trusted_masters.value.includes('213.189.219.243'));
    check('the changed files are reported',
        res.changed.includes('config.local.json')
        && res.changed.includes('master_trust.json')
        && res.changed.includes('panel_processes.json'), res.changed);

    // Clean files: no changes, the overlay is left alone.
    const res2 = cleanup.forget(DEAD, {
        root: tmp, resultsRoot: results, configPath: cfgPath, overlayPath: overlay });
    check('a second pass changes nothing', res2.changed.length === 0, res2.changed);
    check('an empty address changes nothing',
        cleanup.forget('', { root: tmp, resultsRoot: results }).changed.length === 0);

    console.log('--- 2a. port-scoped matching and loopback protection ---');
    const tmp3 = fs.mkdtempSync(path.join(os.tmpdir(), 'mc3_'));
    const res3 = path.join(tmp3, 'results');
    const cfg3 = path.join(tmp3, 'src', 'config.json');
    const ov3 = path.join(res3, 'config.local.json');
    write(cfg3, {
        peers: { value: ['http://10.0.0.5:8000', 'http://10.0.0.5:9000'], help: 'x' },
        trusted_masters: { value: ['10.0.0.5'], help: 'x' },
    });
    write(ov3, {});
    write(path.join(res3, 'peers.json'),
        ['http://10.0.0.5:8000', 'http://10.0.0.5:9000']);
    write(path.join(res3, 'master_trust.json'),
        { 'http://10.0.0.5:8000': 'live', 'http://10.0.0.5:9000': 'dead' });
    const p3 = cleanup.forget('http://10.0.0.5:9000', {
        root: tmp3, resultsRoot: res3, configPath: cfg3, overlayPath: ov3 });
    check('a dead :9000 does not remove the live :8000 peer',
        JSON.stringify(read(path.join(res3, 'peers.json')))
        === JSON.stringify(['http://10.0.0.5:8000']), p3);
    check('the live port TOFU pin and bare trusted host stay',
        read(path.join(res3, 'master_trust.json'))['http://10.0.0.5:8000'] === 'live'
        && !('http://10.0.0.5:9000' in read(path.join(res3, 'master_trust.json')))
        && !('trusted_masters' in read(ov3))
        && JSON.stringify(read(cfg3).trusted_masters.value)
        === JSON.stringify(['10.0.0.5']),
        read(ov3));
    check('the overlay removes only the dead port from peers',
        JSON.stringify(read(ov3).peers)
        === JSON.stringify(['http://10.0.0.5:8000']), read(ov3));
    write(path.join(res3, 'peers.json'),
        ['http://127.0.0.1:8000', 'http://127.0.0.1:9']);
    write(ov3, { peers: ['http://127.0.0.1:8000', 'http://127.0.0.1:9'] });
    const lres = cleanup.forget('http://127.0.0.1:9', {
        root: tmp3, resultsRoot: res3, configPath: cfg3, overlayPath: ov3 });
    check('loopback addresses are never auto-removed',
        lres.skipped === 'loopback' && read(ov3).peers.length === 2
        && read(path.join(res3, 'peers.json')).length === 2,
        (lres, read(ov3)));

    console.log('--- 2b. orphan TOFU pins are pruned, loopback/private kept ---');
    const tmp2 = fs.mkdtempSync(path.join(os.tmpdir(), 'mc2_'));
    const pinResults = path.join(tmp2, 'results');
    write(path.join(pinResults, 'master_trust.json'), {
        'http://213.189.219.243:8000': 'dead',
        'http://127.0.0.1:8000': 'self',
        'http://172.17.0.1:8000': 'docker-self',
        'http://94.249.197.247:8000': 'live',
    });
    write(path.join(pinResults, 'worker_trust.json'), {
        'http://69.173.206.60:8000': 'old-dead',
        'http://94.249.197.247:8000': 'live',
    });
    const pruned = cleanup.pruneOrphanPins({ root: tmp2, resultsRoot: pinResults },
        new Set(['94.249.197.247']));
    const mt2 = read(path.join(pinResults, 'master_trust.json'));
    const wt2 = read(path.join(pinResults, 'worker_trust.json'));
    check('orphan public pins are pruned',
        !mt2['http://213.189.219.243:8000'] && !wt2['http://69.173.206.60:8000']
        && pruned.includes('master_trust.json')
        && pruned.includes('worker_trust.json'), { pruned, mt2, wt2 });
    check('loopback, private self and live pins stay',
        mt2['http://127.0.0.1:8000'] === 'self'
        && mt2['http://172.17.0.1:8000'] === 'docker-self'
        && mt2['http://94.249.197.247:8000'] === 'live'
        && wt2['http://94.249.197.247:8000'] === 'live', { mt2, wt2 });

    console.log('--- 3. the panel uses the cleanup and hides stale nodes ---');
    const req = fs.readFileSync(path.join(ROOT, 'src', 'webserver', 'reqHandler.js'), 'utf8');
    check('the network refresh forgets stale addresses everywhere',
        req.includes('forgetEverywhere(staleUrls)')
        && req.includes('knownMasters.stale('));
    check('overview filters stale addresses from workers and masters',
        req.includes('filterProcessAddresses(p.masters, recent)')
        && req.includes('filterAddresses(info.peers, stale)'));
    check('master and worker trust lists hide stale pins',
        req.includes('data.pins = data.pins.filter') && req.includes('out.pins = out.pins.filter') && req.includes('pruneOrphanPins'));

    console.log(failed ? '\nRESULT: FAIL ' + failed : '\nRESULT: PASS');
    process.exit(failed ? 1 : 0);
}

main();
