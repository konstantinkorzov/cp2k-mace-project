#!/usr/bin/env python3
"""Two-day unreachable addresses: forget them from every saved setting.

No network, no CP2K. Run: python3 test/test_peer_cleanup.py
"""

import json
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "src"), ROOT]

from dftnet.master import peer_cleanup  # noqa: E402

TOTAL = 0
FAILED = 0
DEAD = "http://213.189.219.243:8000"
ALIVE = "http://94.249.197.247:8000"


def check(name, cond, detail=""):
    global TOTAL, FAILED
    TOTAL += 1
    if cond:
        print(f"  PASS {name}")
    else:
        FAILED += 1
        print(f"  FAIL {name}" + (f" - {detail}" if detail else ""))


def write(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def read(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def main():
    with tempfile.TemporaryDirectory() as tmp:
        results = os.path.join(tmp, "results")
        os.makedirs(results)
        cfg_path = os.path.join(tmp, "src", "config.json")
        overlay = os.path.join(results, "config.local.json")
        write(cfg_path, {
            "peers": {"value": [DEAD, ALIVE], "help": "x"},
            "trusted_masters": {"value": ["213.189.219.243",
                                          "94.249.197.247"], "help": "x"},
        })
        write(overlay, {})
        write(os.path.join(results, "peers_candidates.json"), [DEAD, ALIVE])
        write(os.path.join(results, "master_trust.json"), {
            DEAD: "aa", "http://213.189.219.243:9000": "port-variant", ALIVE: "bb"})
        write(os.path.join(results, "worker_trust.json"), {DEAD: "aa", ALIVE: "bb"})
        write(os.path.join(results, "panel_masters.json"), {
            "version": 1, "masters": {
                DEAD: {"last_seen": 1, "height": 1},
                ALIVE: {"last_seen": 1, "height": 2},
            }})
        write(os.path.join(results, "panel_processes.json"), [
            {"id": "worker-1", "masters": [DEAD, ALIVE], "peers": [DEAD]},
            {"id": "master-1", "masters": [], "peers": [ALIVE]},
        ])
        write(os.path.join(results, "peer_downtime.json"), {
            DEAD: 100, ALIVE: 200})

        cfg = {"results_root": results, "output_dir": os.path.join(results, "Cu")}
        res = peer_cleanup.forget_peer(
            DEAD, cfg, config_path=cfg_path, overlay_path=overlay)
        check("the host is reported", res.get("host") == "213.189.219.243", res)
        cands = read(os.path.join(results, "peers_candidates.json"))
        check("peers_candidates.json loses the dead host",
              cands == [ALIVE], cands)
        mt = read(os.path.join(results, "master_trust.json"))
        check("master_trust.json loses only the dead endpoint (port stays)",
              DEAD not in mt and mt.get("http://213.189.219.243:9000")
              == "port-variant" and ALIVE in mt, mt)
        wt = read(os.path.join(results, "worker_trust.json"))
        check("worker_trust.json loses the dead pin",
              DEAD not in wt and ALIVE in wt, wt)
        book = read(os.path.join(results, "panel_masters.json"))
        check("panel_masters.json loses the dead entry",
              DEAD not in book["masters"] and ALIVE in book["masters"], book)
        procs = read(os.path.join(results, "panel_processes.json"))
        check("panel_processes.json loses the dead master from the worker",
              procs[0]["masters"] == [ALIVE] and procs[0]["peers"] == []
              and procs[1]["peers"] == [ALIVE], procs)
        down = read(os.path.join(results, "peer_downtime.json"))
        check("peer_downtime.json loses the dead peer",
              DEAD not in down and ALIVE in down, down)
        over = read(overlay)
        check("the overlay removes the dead peer from peers",
              over.get("peers") == [ALIVE], over)
        check("the overlay removes the dead host from trusted_masters",
              over.get("trusted_masters") == ["94.249.197.247"], over)
        base_now = read(cfg_path)
        check("the tracked base config is never rewritten",
              base_now["peers"]["value"] == [DEAD, ALIVE]
              and base_now["trusted_masters"]["value"]
              == ["213.189.219.243", "94.249.197.247"], base_now)
        check("changed files are named",
              "peers_candidates.json" in res["changed"]
              and "config.local.json" in res["changed"], res)

        # An overlay that only repeats the base minus the dead host is pruned
        # back to the default shape when it becomes equal to the base?  The
        # base still has the dead host, so the overlay must keep the filtered
        # list.  An overlay that overrides with an alive-only list is clean.
        write(overlay, {"peers": [ALIVE], "trusted_masters": ["94.249.197.247"]})
        res2 = peer_cleanup.forget_peer(
            DEAD, cfg, config_path=cfg_path, overlay_path=overlay)
        over2 = read(overlay)
        check("an overlay without the dead host is left as is",
              over2 == {"peers": [ALIVE],
                        "trusted_masters": ["94.249.197.247"]}, over2)
        check("nothing claims a change when the files are clean",
              res2.get("changed") == [], res2)

        # An empty input is harmless.
        check("an empty url changes nothing",
              peer_cleanup.forget_peer("", cfg).get("changed") == [])

        # A-5: a dead port must not take a live peer or a bare trusted host
        # with it; loopback is never auto-removed.
        with tempfile.TemporaryDirectory() as tmp2:
            res2 = os.path.join(tmp2, "results")
            os.makedirs(res2)
            c2 = os.path.join(tmp2, "src", "config.json")
            o2 = os.path.join(res2, "config.local.json")
            write(c2, {
                "peers": {"value": ["http://10.0.0.5:8000",
                                    "http://10.0.0.5:9000"], "help": "x"},
                "trusted_masters": {"value": ["10.0.0.5"], "help": "x"},
            })
            write(o2, {})
            write(os.path.join(res2, "peers.json"),
                  ["http://10.0.0.5:8000", "http://10.0.0.5:9000"])
            write(os.path.join(res2, "master_trust.json"), {
                "http://10.0.0.5:8000": "live",
                "http://10.0.0.5:9000": "dead"})
            write(os.path.join(res2, "panel_processes.json"), [
                {"masters": ["http://10.0.0.5:8000", "http://10.0.0.5:9000"]}])
            cfg2 = {"results_root": res2, "output_dir": os.path.join(res2, "Cu")}
            peer_cleanup.forget_peer(
                "http://10.0.0.5:9000", cfg2,
                config_path=c2, overlay_path=o2)
            check("a dead :9000 keeps the live :8000 peer",
                  "http://10.0.0.5:8000" in read(
                      os.path.join(res2, "peers.json")), read(
                      os.path.join(res2, "peers.json")))
            mt2 = read(os.path.join(res2, "master_trust.json"))
            check("the live port TOFU pin and bare trusted host stay",
                  mt2.get("http://10.0.0.5:8000") == "live"
                  and "http://10.0.0.5:9000" not in mt2
                  and "trusted_masters" not in read(o2), (mt2, read(o2)))
            check("the overlay removes only the dead port from peers",
                  read(o2).get("peers") == ["http://10.0.0.5:8000"],
                  read(o2))
            write(os.path.join(res2, "peers.json"),
                  ["http://127.0.0.1:8000", "http://127.0.0.1:9"])
            write(o2, {"peers": ["http://127.0.0.1:8000",
                                 "http://127.0.0.1:9"]})
            lres = peer_cleanup.forget_peer(
                "http://127.0.0.1:9", cfg2, config_path=c2, overlay_path=o2)
            check("loopback addresses are never auto-removed",
                  lres.get("skipped") == "loopback"
                  and lres.get("changed") == []
                  and len(read(o2)["peers"]) == 2, lres)

    print(f"\nTOTAL={TOTAL} FAILED={FAILED}")
    return 0 if FAILED == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
