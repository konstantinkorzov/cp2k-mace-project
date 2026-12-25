#!/usr/bin/env python3
"""v30.1 master core: open sizes, the 50/25/25 roll, novelty, the result queue.

No CP2K, no HTTP: these are the decisions the master makes around a template -
which size to offer, whether a template may be issued, whether a result may be
queued - and the same functions a peer repeats over the chain prefix.

Run: python3 test/test_v301_templates.py
"""

import os
import shutil
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "src"), ROOT]

import _v301_chain as v301  # noqa: E402

from dftnet import chain  # noqa: E402
from dftnet.core import reasons as rc  # noqa: E402
from dftnet.master import templates as mt  # noqa: E402
from dftnet.protocol import crypto, pq  # noqa: E402
from dftnet.protocol import fingerprint as fp  # noqa: E402
from dftnet.protocol import geometry as draw  # noqa: E402
from dftnet.protocol import template as tpl  # noqa: E402

TOTAL = 0
FAILED = 0
BASE = "ab" * 32


def check(name, cond, detail=""):
    global TOTAL, FAILED
    TOTAL += 1
    if cond:
        print(f"  PASS {name}")
    else:
        FAILED += 1
        print(f"  FAIL {name}" + (f" - {detail}" if detail else ""))


def payable(seed_byte: int) -> str:
    seed = bytes([seed_byte]) * 32
    return crypto.address_v2_from_keys(
        crypto.public_key_from_seed(seed),
        pq.public_from_seed(pq.seed_from_ed25519(seed)))


WORKER = payable(0x22)
ASSEMBLER = payable(0x11)


def make(n_atoms: int = 2, nonce: int = 7, base: str = BASE,
         dim: int = 3, composition: dict | None = None) -> dict:
    return tpl.make_template(system="Cu", composition=composition or {"Cu": 1},
                             dim=dim, n_atoms=n_atoms, nonce=nonce,
                             base_id=base, worker_address=WORKER)


def fingerprint_tests():
    print("--- the structural fingerprint ---")
    geometry = [[0.0, 0.0, 0.0], [2.3, 0.0, 0.0]]
    species = ["Cu", "Cu"]
    a = fp.fingerprint_of(geometry, species, 0, 1)
    permuted = fp.fingerprint_of([geometry[1], geometry[0]], species, 0, 1)
    shifted = fp.fingerprint_of([[10.0, -5.0, 3.0], [12.3, -5.0, 3.0]],
                                species, 0, 1)
    wider = fp.fingerprint_of([[0.0, 0.0, 0.0], [2.6001, 0.0, 0.0]],
                              species, 0, 1)
    other_spin = fp.fingerprint_of(geometry, species, 0, 3)
    check("a permuted structure is the same",
          fp.same_structure(a, permuted))
    check("a translated structure is the same", fp.same_structure(a, shifted))
    check("a 0.3 A longer bond is another structure",
          not fp.same_structure(a, wider))
    check("another multiplicity is another result",
          not fp.same_structure(a, other_spin))
    compound = fp.fingerprint_of([[0, 0, 0], [2, 0, 0], [4, 0, 0]],
                                 ["Al", "Al", "O"], 0, 2)
    check("a compound groups distances by element pair",
          set(compound["pairs"]) == {"Al-Al", "Al-O"}
          and compound["composition"] == {"Al": 2, "O": 1})


def size_tests():
    print("--- open sizes and the 50/25/25 roll ---")
    check("empty counts: the first three sizes are open",
          mt.open_sizes(2, {}) == [2, 3, 4])
    check("a closed size is dropped from the offer",
          mt.open_sizes(2, {2: 10}) == [3, 4])
    check("a reserved slot closes the size too",
          mt.open_sizes(2, mt.counts_with_reserved({}, {2: 10})) == [3, 4])
    check("all three sizes closed -> nothing to offer",
          mt.open_sizes(2, {2: 10, 3: 28, 4: 52}) == [])
    check("a compound steps by a formula unit",
          mt.open_sizes(5, {}, formula_size=5) == [5, 10, 15])
    check("the compound quota counts formula units",
          mt.open_sizes(5, {5: 10}, formula_size=5) == [10, 15])
    check("counts and reservations add up",
          mt.counts_with_reserved({2: 9}, {2: 1}) == {2: 10})

    sizes = [2, 3, 4]
    check("roll 0..49 picks the floor",
          all(mt.pick_size(sizes, r) == 2 for r in (0, 25, 49)))
    check("roll 50..74 picks floor + 1",
          all(mt.pick_size(sizes, r) == 3 for r in (50, 60, 74)))
    check("roll 75..99 picks floor + 2",
          all(mt.pick_size(sizes, r) == 4 for r in (75, 90, 99)))
    check("with two sizes the weights renormalise",
          mt.pick_size([3, 4], 49) == 3 and mt.pick_size([3, 4], 60) == 4)
    check("no sizes - no template", mt.pick_size([], 5) is None)


def issue_tests():
    print("--- may this template be issued? ---")
    t = make()
    check("a fresh template at the floor is allowed",
          mt.issue_problems(t, counts={}, floor_n=2,
                            allowed_bases={BASE}) == [],
          mt.issue_problems(t, counts={}, floor_n=2,
                            allowed_bases={BASE})[:2])
    check("a stale base is refused",
          rc.has_code(mt.issue_problems(t, counts={}, floor_n=2,
                                        allowed_bases={"cd" * 32}),
                      rc.TEMPLATE_BASE))
    check("a size below the floor is refused",
          rc.has_code(mt.issue_problems(make(n_atoms=2), counts={},
                                        floor_n=3), rc.QUOTA))
    check("a closed size is refused",
          rc.has_code(mt.issue_problems(t, counts={2: 10}, floor_n=2),
                      rc.QUOTA))
    check("a reserved slot closes the size before the result exists",
          rc.has_code(mt.issue_problems(t, counts={2: 9}, floor_n=2,
                                        reserved={2: 1}), rc.QUOTA))
    mine = mt.template_fingerprint(t, 0, 1)
    check("a structure already in the chain is not offered",
          rc.has_code(mt.issue_problems(t, counts={}, floor_n=2, known=[mine]),
                      rc.TEMPLATE_DUPLICATE))
    bad = dict(t, worker_address="nope")
    check("a template with an invalid payout cannot be issued",
          rc.has_code(mt.issue_problems(bad, counts={}, floor_n=2),
                      rc.TEMPLATE_PAYOUT))


def accept_tests():
    print("--- may this result be queued? ---")
    t = make()
    species, points = draw.expected_template_geometry(t)
    result = {"template": t, "geometry": points.tolist(), "species": species,
              "state_sha256": "ab" * 32}
    check("the draw of its own template is accepted",
          mt.result_accept_problems(result, counts={}, floor_n=2,
                                    allowed_bases={BASE}) == [],
          mt.result_accept_problems(result, counts={}, floor_n=2,
                                    allowed_bases={BASE})[:2])
    check("a foreign base is refused",
          rc.has_code(mt.result_accept_problems(
              result, counts={}, floor_n=2, allowed_bases={"cd" * 32}),
              rc.TEMPLATE_BASE))
    moved = dict(result, geometry=[[float(x) + 0.3 for x in p] for p in
                                   points.tolist()])
    check("a hand-picked geometry is refused",
          rc.has_code(mt.result_accept_problems(moved, counts={}, floor_n=2),
                      rc.BLOCK_GEOMETRY))
    bad_state = dict(result, state_sha256="xyz")
    check("a result without a state hash is refused",
          rc.has_code(mt.result_accept_problems(bad_state, counts={},
                                                floor_n=2),
                      rc.TEMPLATE_SHAPE))
    known = [fp.fingerprint_of(points.tolist(), species, 0, 1)]
    check("a duplicate of the chain prefix is refused",
          rc.has_code(mt.result_accept_problems(result, counts={}, floor_n=2,
                                                known=known),
                      rc.TEMPLATE_DUPLICATE))
    check("a closed size refuses the result",
          rc.has_code(mt.result_accept_problems(result, counts={2: 10},
                                                floor_n=2), rc.QUOTA))
    check("a known structure is a duplicate even when its size closed",
          rc.codes_of(mt.result_accept_problems(
              result, counts={2: 10}, floor_n=4, known=known))
          == [rc.TEMPLATE_DUPLICATE],
          mt.result_accept_problems(result, counts={2: 10}, floor_n=4,
                                    known=known))
    check("a known structure is a duplicate even below the floor",
          rc.codes_of(mt.result_accept_problems(
              result, counts={}, floor_n=4, known=known))
          == [rc.TEMPLATE_DUPLICATE])


def queue_tests():
    print("--- the pending queue ---")
    q = mt.ResultQueue()
    t1 = make(n_atoms=4, nonce=11)
    t2 = make(n_atoms=4, nonce=12)
    s1, p1 = draw.expected_template_geometry(t1)
    s2, p2 = draw.expected_template_geometry(t2)
    f1 = fp.fingerprint_of(p1.tolist(), s1, 0, 1)
    f2 = fp.fingerprint_of(p2.tolist(), s2, 0, 1)
    check("the first result is queued", q.add(t1, {"n": 1}, f1) and len(q) == 1)
    check("the same template twice is one entry",
          not q.add(t1, {"n": 1}, f1) and len(q) == 1)
    check("another template with the same draw is a duplicate",
          not q.add(t2, {"n": 2}, f1) and len(q) == 1)
    check("another structure is queued", q.add(t2, {"n": 2}, f2) and len(q) == 2)
    check("fingerprints of the queue are exposed",
          len(q.fingerprints()) == 2)
    item = q.pop(t1["template_hash"])
    check("one item can be taken out",
          item is not None and item["template"] == t1 and len(q) == 1)
    check("popping an unknown item is None", q.pop("00" * 32) is None)
    items = q.drain()
    check("drain returns what is left and empties the queue",
          len(items) == 1 and len(q) == 0)


def flow_tests():
    print("--- acceptance flow and the assembly-time re-check ---")
    t = make(n_atoms=3, nonce=77)
    species, points = draw.expected_template_geometry(t)
    result = {"template": t, "geometry": points.tolist(), "species": species,
              "state_sha256": "ab" * 32}
    q = mt.ResultQueue()
    calls = []

    def verify(one):
        calls.append(1)
        return {"valid": True, "reason": ""}

    out = mt.accept_result(result, counts={}, floor_n=2,
                           allowed_bases={BASE}, verify=verify, queue=q)
    check("a valid result is queued", out["status"] == "queued" and len(q) == 1,
          out)
    check("the verifier ran once", len(calls) == 1)
    again = mt.accept_result(result, counts={}, floor_n=2,
                             allowed_bases={BASE}, verify=verify, queue=q)
    check("the same result is a duplicate", again["status"] == "duplicate"
          and len(q) == 1)
    check("the duplicate did not pay a second CP2K run", len(calls) == 1)

    bad = mt.accept_result(result, counts={}, floor_n=2,
                           allowed_bases={"cd" * 32}, verify=verify, queue=q)
    check("a stale base never reaches the verifier",
          bad["status"] == "rejected" and len(calls) == 1)

    def refuse(one):
        calls.append(1)
        return {"valid": False, "reason": "SCF did not converge",
                "code": rc.NOT_CONVERGED}

    t2 = make(n_atoms=3, nonce=78)
    species2, points2 = draw.expected_template_geometry(t2)
    other = {"template": t2, "geometry": points2.tolist(),
             "species": species2, "state_sha256": "cd" * 32}
    refused = mt.accept_result(other, counts={}, floor_n=2,
                               allowed_bases={BASE}, verify=refuse, queue=q)
    check("a failed CP2K check is not queued",
          refused["status"] == "rejected"
          and rc.has_code(refused["problems"], rc.NOT_CONVERGED)
          and len(q) == 1)

    item = q._items[t["template_hash"]]
    check("a queued item passes the fresh re-check",
          mt.ready_for_block(item, counts={}, floor_n=2,
                             allowed_bases={BASE}) == [])
    check("the queue excludes itself from the duplicate check",
          q.fingerprints(except_hash=t["template_hash"]) == [])
    mine = q.fingerprints()
    stale = mt.ready_for_block(item, counts={}, floor_n=2,
                               allowed_bases={BASE}, known=mine)
    check("a duplicate that appeared while CP2K ran is refused",
          rc.has_code(stale, rc.TEMPLATE_DUPLICATE), stale[:2])
    moved = mt.ready_for_block(item, counts={}, floor_n=2,
                               allowed_bases={"cd" * 32})
    check("a base that left the window is refused",
          rc.has_code(moved, rc.TEMPLATE_BASE), moved[:2])
    closed = mt.ready_for_block(item, counts={3: 28}, floor_n=2,
                                allowed_bases={BASE})
    check("a size closed meanwhile is refused", rc.has_code(closed, rc.QUOTA))


def assemble_tests():
    print("--- the queue drains only what is still valid ---")
    t1 = make(n_atoms=4, nonce=81)
    t2 = make(n_atoms=4, nonce=82)
    s1, p1 = draw.expected_template_geometry(t1)
    s2, p2 = draw.expected_template_geometry(t2)
    f1 = fp.fingerprint_of(p1.tolist(), s1, 0, 1)
    f2 = fp.fingerprint_of(p2.tolist(), s2, 0, 1)
    item1 = {"template": t1,
             "result": {"geometry": p1.tolist(), "species": s1,
                        "state_sha256": "ab" * 32},
             "verdict": {"valid": True, "state_sha256": "ab" * 32},
             "fingerprint": f1}
    item2 = {"template": t2,
             "result": {"geometry": p2.tolist(), "species": s2,
                        "state_sha256": "cd" * 32},
             "verdict": {"valid": True, "state_sha256": "cd" * 32},
             "fingerprint": f2}

    def run(items, *, known=(), bases=None, counts_after=None):
        q = mt.ResultQueue()
        for item in items:
            q._items[item["template"]["template_hash"]] = item
            q._fingerprints.append(item["fingerprint"])
        state = {"written": 0}
        calls = []

        def counts_fn():
            if counts_after is not None and state["written"] >= 1:
                return counts_after
            return {}

        def assemble(item):
            calls.append(item["template"]["template_hash"])
            state["written"] += 1
            return f"block-{state['written']}"

        out = mt.assemble_ready(
            q, counts_fn=counts_fn, floor_n=2,
            allowed_bases_fn=lambda: set(bases if bases is not None else {BASE}),
            known_fn=lambda: list(known), assemble=assemble)
        return out, calls, q

    out, calls, q = run([item1, item2])
    check("both valid results become blocks",
          [r["status"] for r in out] == ["written", "written"]
          and calls == [t1["template_hash"], t2["template_hash"]], out)
    check("the queue is empty after the batch", len(q) == 0)

    local2 = dict(item2, local=True)
    out, calls, _ = run([item1, local2])
    check("a local result is assembled before an older remote one",
          calls == [t2["template_hash"], t1["template_hash"]], calls)

    out, calls, _ = run([item1, item2], known=[f1])
    check("a structure that reached the chain meanwhile is dropped",
          out[0]["status"] == "dropped"
          and rc.has_code(out[0]["problems"], rc.TEMPLATE_DUPLICATE)
          and calls == [t2["template_hash"]], out)

    out, calls, _ = run([item1, item2], bases={"cd" * 32})
    check("a stale base drops the item without a block",
          all(r["status"] == "dropped" for r in out) and calls == [])

    out, calls, _ = run([item1, item2], counts_after={4: 52})
    check("a size closed by the first write drops the second",
          out[0]["status"] == "written" and out[1]["status"] == "dropped"
          and rc.has_code(out[1]["problems"], rc.QUOTA)
          and len(calls) == 1, out)

    q = mt.ResultQueue()
    q._items[t1["template_hash"]] = item1
    q._fingerprints.append(f1)
    out = mt.assemble_ready(
        q, counts_fn=lambda: {}, floor_n=2,
        allowed_bases_fn=lambda: {BASE}, known_fn=lambda: [],
        assemble=lambda item: None)
    check("a failed assembly is reported and the result is kept",
          out[0]["status"] == "failed" and len(q) == 1, out)

    no_verdict = dict(item1)
    no_verdict.pop("verdict")
    out, calls, q = run([no_verdict])
    check("an item without a CP2K verdict stays queued as pending",
          out[0]["status"] == "pending" and calls == []
          and len(q) == 1 and q.items()[0].get("verdict") is None, out)
    wrong_state = dict(item1,
                       verdict={"valid": True, "state_sha256": "ef" * 32})
    out, calls, _ = run([wrong_state])
    check("a verdict for another state file is dropped",
          out[0]["status"] == "dropped"
          and rc.has_code(out[0]["problems"], rc.BLOCK_STATE)
          and calls == [], out)
    refused = dict(item1, verdict={"valid": False, "reason": "no"})
    out, calls, _ = run([refused])
    check("a refused verdict is dropped",
          out[0]["status"] == "dropped" and calls == [], out)


def persistence_tests(tmp: str):
    print("--- the queue survives a restart ---")
    path = os.path.join(tmp, "queue.json")
    q = mt.ResultQueue(path)
    t1 = make(n_atoms=4, nonce=41)
    t2 = make(n_atoms=4, nonce=42)
    s1, p1 = draw.expected_template_geometry(t1)
    s2, p2 = draw.expected_template_geometry(t2)
    f1 = fp.fingerprint_of(p1.tolist(), s1, 0, 1)
    f2 = fp.fingerprint_of(p2.tolist(), s2, 0, 1)
    q.add(t1, {"geometry": p1.tolist()}, f1)
    q.add(t2, {"geometry": p2.tolist()}, f2)
    check("the queue file is written", os.path.exists(path))
    again = mt.ResultQueue(path)
    check("a restarted queue has the results", len(again) == 2)
    check("fingerprints come back too", len(again.fingerprints()) == 2)
    check("a result is still a duplicate after a restart",
          not again.add(t2, {}, f2))
    again.pop(t1["template_hash"])
    check("pop is persisted", len(mt.ResultQueue(path)) == 1)
    again.drain()
    check("drain is persisted", len(mt.ResultQueue(path)) == 0)

    broken = os.path.join(tmp, "broken.json")
    with open(broken, "w", encoding="utf-8") as f:
        f.write("{not json")
    check("a broken queue file starts empty", len(mt.ResultQueue(broken)) == 0)
    other = os.path.join(tmp, "other.json")
    with open(other, "w", encoding="utf-8") as f:
        f.write('{"schema": 99, "items": [{"template": {}}]}')
    check("another schema starts empty", len(mt.ResultQueue(other)) == 0)


def prefix_tests(tmp: str):
    print("--- fingerprints over the chain prefix ---")
    d = os.path.join(tmp, "Cu")
    v301.write_genesis(d, name="Cu")
    t = tpl.make_template(system="Cu", composition={"Cu": 1}, dim=3,
                          n_atoms=2, nonce=1,
                          base_id=chain.list_blocks(d)[-1]["block_id"],
                          worker_address=WORKER)
    h2 = v301.append_block(d, worker=WORKER, assembler=ASSEMBLER,
                           template=t, n=2, dim=3, nonce=1)
    species, points = draw.expected_template_geometry(t)
    known = mt.prefix_fingerprints(d)
    check("a chain with one computed block gives one fingerprint",
          len(known) == 1, known)
    direct = fp.fingerprint_of(points.tolist(), species,
                               h2["charge"], h2["multiplicity"])
    check("the prefix fingerprint is the block's structure",
          fp.same_structure(known[0], direct))
    again = mt.prefix_fingerprints(d)
    check("the cache returns the same list", again is known)


def main():
    tmp = tempfile.mkdtemp(prefix="v301_templates_")
    try:
        fingerprint_tests()
        size_tests()
        issue_tests()
        accept_tests()
        queue_tests()
        flow_tests()
        assemble_tests()
        persistence_tests(tmp)
        prefix_tests(tmp)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print(f"\nRESULT: {'PASS' if not FAILED else 'FAIL'} "
          f"({TOTAL - FAILED}/{TOTAL})")
    return 0 if not FAILED else 1


if __name__ == "__main__":
    sys.exit(main())
