"""Parity: the graph's pool against the old read (search._read_graph) on the same store, over every occupied cell.

docs/GRAPH-ARCHITECTURE.md section 3.5 / plan PR 24 gate "parity 100% over every occupied cell". For each res-8 cell
that holds an offer, both reads are run for a circle at the cell's centre; the venue sets and the (offer, venue) pair
sets must be equal. 1 km circles cover each cell and its ring (edges are 0.47-0.58 km), so every served offer is
compared at least once; a sample of cells is also run at 3 miles (the default radius) and at 25 miles (the box form).

The old read is the pool the ask path reads, before any rule that depends on the moment asked.

    python -m dealfinder.atlas.graph.parity --graph <graph.db> --src <.backup copy of atlas.db> [--mode full|sample]
"""
from __future__ import annotations

import argparse
import json
import random
import sys
import time
from pathlib import Path

from . import conn as C
from . import read as R

RADII = {"cell": 1000.0, "default": 4828.0, "wide": 40234.0}
SAMPLE = {"full": {"cell": None, "default": 300, "wide": 30}, "sample": {"cell": 400, "default": 40, "wide": 5}}


def _old(lat, lon, radius_m):
    from .. import search
    venues, deals = search._read_graph(lat, lon, radius_m)
    vids = {v["venue_id"] for v in venues}
    pairs = {(d["deal_id"], (d.get("venue") or {}).get("venue_id")) for d in deals}
    return vids, pairs


def run(graph: Path | str, mode: str = "full", seed: int = 20261209, max_examples: int = 20) -> dict:
    """Compare on the store the product modules are pointed at now (build.py calls this inside its snapshot)."""
    con = C.connect_query(graph)
    m = C.meta(con)
    cells = con.execute("SELECT cell, lat, lon FROM location WHERE res = 8 AND n_offers > 0 ORDER BY cell").fetchall()
    rnd = random.Random(seed)
    plan = []
    for name, radius in RADII.items():
        n = SAMPLE[mode][name]
        pick = cells if n is None or n >= len(cells) else rnd.sample(cells, n)
        plan += [(name, radius, c) for c in pick]
    out = {"mode": mode, "cells": 0, "differ_cells": 0, "by_radius": {}, "examples": [], "build_id": m["build_id"]}
    t_old = t_new = 0.0
    for name, radius, (cell, lat, lon) in plan:
        a = time.perf_counter()
        ov, op = _old(lat, lon, radius)
        b = time.perf_counter()
        cur = con.cursor()
        vs, np_ = R.pool(cur, lat, lon, radius)
        cur.close()
        c = time.perf_counter()
        t_old += b - a
        t_new += c - b
        nv = {v["venue_id"] for v in vs}
        r = out["by_radius"].setdefault(name, {"radius_m": radius, "cells": 0, "differ": 0, "pairs_old": 0,
                                               "pairs_graph": 0, "venues_old": 0, "venues_graph": 0})
        r["cells"] += 1
        r["pairs_old"] += len(op)
        r["pairs_graph"] += len(np_)
        r["venues_old"] += len(ov)
        r["venues_graph"] += len(nv)
        out["cells"] += 1
        if ov != nv or op != np_:
            r["differ"] += 1
            out["differ_cells"] += 1
            if len(out["examples"]) < max_examples:
                out["examples"].append({"cell": cell, "radius": name, "venues_only_old": sorted(ov - nv)[:5],
                                        "venues_only_graph": sorted(nv - ov)[:5],
                                        "pairs_only_old": sorted(op - np_)[:5], "pairs_only_graph": sorted(np_ - op)[:5]})
    con.close()
    out["old_read_ms_mean"] = round(t_old * 1000 / max(1, out["cells"]), 2)
    out["graph_read_ms_mean"] = round(t_new * 1000 / max(1, out["cells"]), 2)
    out["parity_pct"] = round(100.0 * (out["cells"] - out["differ_cells"]) / max(1, out["cells"]), 3)
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--graph", required=True)
    ap.add_argument("--src", required=True, help="the .backup copy the graph was built from")
    ap.add_argument("--mode", default="full", choices=("full", "sample"))
    a = ap.parse_args(argv)
    from .build import _reading
    with _reading(Path(a.src).resolve()):
        res = run(a.graph, a.mode)
    json.dump(res, sys.stdout, indent=1)
    print()
    return 0 if res["differ_cells"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
