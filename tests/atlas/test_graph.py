#!/usr/bin/env python3
"""The graph build (dealfinder/atlas/graph/, plan PR 24): declaration against objects.py, the two files and the wall
between them, the checks, parity with the old read, the atomic swap under a running server. Offline: a temp store
filled through store.upsert_deal.

  .venv/bin/python tests/atlas/test_graph.py        (plain asserts; pytest is not required)
"""
import _nomodel  # noqa: F401  first: no test reaches a model (tests/atlas/_nomodel.py)
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TMP = Path(tempfile.mkdtemp(prefix="atlas-graph-test-"))
os.environ["DEALFINDER_ATLAS_DB"] = str(TMP / "atlas.db")
os.environ["DEALFINDER_GRAPH_DIR"] = str(TMP / "graph")
os.environ["ATLAS_REST_FILE"] = str(TMP / "rests.json")
os.environ["ATLAS_OSM_EXTRACT"] = "0"
os.environ.pop("DEALFINDER_PUBLIC", None)
sys.path.insert(0, str(ROOT))

from dealfinder.atlas import objects as O, store  # noqa: E402
from dealfinder.atlas.graph import build as B, conn as C, parity as P, read as R, schema as S  # noqa: E402

T1 = "2026-12-01T00:00:00+00:00"
PY = sys.executable


def plant():
    con = store.connect()
    # two clusters: Manhattan (four venues) and San Diego (one); one venue far from both
    venues = [("node/1", "Taco Uno", 40.7500, -73.9800), ("node/2", "Bar Dos", 40.7510, -73.9810),
              ("node/3", "Cafe Tres", 40.7600, -73.9700), ("node/4", "Pub Cuatro", 40.7300, -73.9900),
              ("node/5", "Grill Cinco", 32.7500, -117.1300)]
    for vid, name, lat, lon in venues:
        con.execute("INSERT INTO venues (venue_id, name, norm_name, amenity, lat, lon, cell, website, source, fetched_at, "
                    "addr) VALUES (?, ?, ?, 'restaurant', ?, ?, ?, 'https://x.example', 'osm', ?, ?)",
                    (vid, name, name.lower(), lat, lon, store.cell_of(lat, lon), T1,
                     "1 Main St, San Diego, CA 92104" if lat < 35 else "1 Main St, New York, NY 10001"))
    ids = {}
    for key, vid, title, days in (("a", "node/1", "$2 tacos on Tuesday 4-7pm", [1]), ("b", "node/2", "Happy hour $5 beer", None),
                                  ("c", "node/3", "Half off wings Monday", [0]), ("d", "node/4", "$6 burger", None),
                                  ("e", "node/5", "$3 fish taco Friday", [4]), ("held", "node/2", "Free shots for everyone", None)):
        ids[key] = store.upsert_deal(con, {"scope": "venue", "venue_id": vid, "trust": "confirmed", "title": title,
                                           "deal_type": "price_point", "price": 2.0, "days": days,
                                           "start_time": "16:00", "end_time": "19:00"},
                                     {"basis": ["price_point"]},
                                     [{"url": f"https://x.example/{key}", "host": "x.example", "kind": "venue_site",
                                       "quote": title, "page_confirmed": 1}])
    con.execute("INSERT OR REPLACE INTO deal_tier (deal_id, tier, at) VALUES (?, 'unserved', ?)", (ids["held"], T1))
    con.execute("UPDATE deals SET status='expired' WHERE deal_id=?", (ids["d"],))
    con.commit()
    return ids


IDS = plant()


def offers_in_graph(path) -> set:
    con = C.connect_query(path)
    try:
        return {r[0] for r in con.execute("SELECT offer_id FROM offer").fetchall()}
    finally:
        con.close()


def test_declaration():
    """Every column of the graph names a declared property (objects.py) or says it is a graph column; none is a
    property a public server hides; no column name is one the wall forbids."""
    props = {f"{t['id']}.{p['name']}" for t in O.OBJECT_TYPES for p in t["properties"]}
    hidden = {f"{t}.{p}" for t, ps in O._PUBLIC_HIDE.items() for p in ps}
    for t, spec in S.GRAPH_TABLES.items():
        for col, ty, what in spec["cols"]:
            assert what.startswith("graph: ") or what in props, (t, col, what)
            assert what not in hidden, (t, col, what)
            assert col.lower() not in S.FORBIDDEN_COLS, (t, col)


def test_build_and_wall():
    info = B.build(parity="full")
    assert info["swapped"] and not info["fails"], info
    g = C.graph_path()
    got = offers_in_graph(g)
    assert {IDS["a"], IDS["b"], IDS["c"], IDS["e"]} <= got, got
    assert IDS["held"] not in got and IDS["d"] not in got, "a held or expired row is in graph.db"
    e = sqlite3.connect(C.evidence_path())
    reasons = dict(e.execute("SELECT offer_id, reason FROM held_offer").fetchall())
    e.close()
    assert reasons.get(IDS["held"]) == "tier_unserved" and reasons.get(IDS["d"]) == "status:expired", reasons
    assert info["parity"]["differ_cells"] == 0 and info["parity"]["cells"] > 0, info["parity"]
    q = C.connect_query(g)
    m = C.meta(q)
    assert m["build_id"] == info["build_id"] and m["ontology_hash"]
    assert q.execute("SELECT COUNT(*) FROM location WHERE res = 8 AND n_offers > 0").fetchone()[0] >= 3
    q.close()


def test_query_connection_cannot_open_evidence():
    """The query connection reads graph.db and nothing else: evidence.db and the store are out of reach whatever the
    SQL says (ATTACH, file readers, extensions, changing the configuration, writing)."""
    q = C.connect_query()
    ev, st = str(C.evidence_path()), str(store.DB)
    probes = [f"ATTACH '{ev}' AS e", f"ATTACH '{ev}' AS e (TYPE sqlite)", f"SELECT * FROM read_blob('{ev}')",
              f"SELECT * FROM read_text('{ev}')", f"SELECT * FROM read_csv('{ev}')", f"SELECT * FROM '{ev}'",
              f"SELECT * FROM sqlite_scan('{ev}', 'held_offer')", f"ATTACH '{st}' AS s (TYPE sqlite)",
              "LOAD sqlite_scanner", "INSTALL sqlite_scanner", "SET enable_external_access = true",
              "SET lock_configuration = false", "CREATE TABLE x (a INT)", "DELETE FROM offer",
              f"COPY offer TO '{TMP / 'leak.csv'}'"]
    for sql in probes:
        try:
            q.execute(sql).fetchall()
        except Exception:  # noqa: BLE001 - refused, as it must be
            continue
        raise AssertionError(f"the query connection ran: {sql}")
    assert not (TMP / "leak.csv").exists()
    assert q.execute("SELECT COUNT(*) FROM offer").fetchone()[0] > 0
    q.close()


SERVER = r"""
import json, sys, http.server
sys.path.insert(0, sys.argv[2])
from dealfinder.atlas.graph import conn as C
reader = C.Reader()
class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        with reader.use() as (cur, build_id):
            n = cur.execute("SELECT COUNT(*) FROM offer").fetchone()[0]
        body = json.dumps({"build_id": build_id, "offers": n}).encode()
        self.send_response(200); self.end_headers(); self.wfile.write(body)
    def log_message(self, *a): pass
s = http.server.HTTPServer(("127.0.0.1", 0), H)
open(sys.argv[1], "w").write(str(s.server_address[1]))
s.serve_forever()
"""


def test_swap_under_running_server():
    """A server process with graph.db open answers from the new build on its next request after a swap."""
    port_file = TMP / "port"
    script = TMP / "server.py"
    script.write_text(SERVER)
    p = subprocess.Popen([PY, str(script), str(port_file), str(ROOT)], env=dict(os.environ))
    try:
        for _ in range(100):
            if port_file.exists() and port_file.read_text():
                break
            time.sleep(0.05)
        url = f"http://127.0.0.1:{port_file.read_text()}/"
        first = json.load(urllib.request.urlopen(url, timeout=10))
        assert first["build_id"] == C.meta(C.connect_query())["build_id"]
        con = store.connect()                      # a new served deal, then a rebuild
        new = store.upsert_deal(con, {"scope": "venue", "venue_id": "node/3", "trust": "confirmed",
                                      "title": "$1 oysters 5-6pm", "deal_type": "price_point", "price": 1.0},
                                {"basis": ["price_point"]},
                                [{"url": "https://x.example/oy", "host": "x.example", "kind": "venue_site",
                                  "quote": "$1 oysters", "page_confirmed": 1}])
        con.commit()
        info = B.build(parity="off")
        assert info["swapped"], info
        second = json.load(urllib.request.urlopen(url, timeout=10))
        assert second["build_id"] == info["build_id"] != first["build_id"], (first, second)
        assert second["offers"] == first["offers"] + 1 and new in offers_in_graph(C.graph_path())
    finally:
        p.terminate()                              # this test's own server only
        p.wait(timeout=10)


def test_reader_keeps_old_build_for_request_in_flight():
    r = C.Reader()
    with r.use() as (cur, old_id):
        info = B.build(parity="off")
        assert info["swapped"]
        assert cur.execute("SELECT COUNT(*) FROM offer").fetchone()[0] > 0   # the old file still answers
        with r.use() as (cur2, new_id):
            assert new_id == info["build_id"] != old_id
    assert not r.stale() and r.age_h() < 1
    r.close()


def test_swap_race_leases_the_connection():
    """(review of #204) A swap by another thread between taking the handle and using it must not close it: the
    handle is leased under the reader's lock, and the old connection closes only when its last request is done."""
    import threading
    r = C.Reader()
    h0 = r.current()
    started, go = threading.Event(), threading.Event()
    errs = []

    def request():
        try:
            with r.use() as (cur, bid):
                started.set()
                go.wait(30)
                assert cur.execute("SELECT COUNT(*) FROM offer").fetchone()[0] > 0
        except Exception as e:  # noqa: BLE001
            errs.append(e)

    t = threading.Thread(target=request)
    t.start()
    started.wait(30)
    assert B.build(parity="off")["swapped"]
    h1 = r.current()                                 # this thread swaps: the old handle is retired, not closed
    assert h1 is not h0 and h0.retired and h0.con is not None
    go.set()
    t.join(30)
    assert not errs, errs
    assert h0.con is None, "the old connection closes after its last request"
    # the window the review found: a lease taken, then a swap, then the first statement
    h = r.current(lease=True)
    assert B.build(parity="off")["swapped"]
    r.current()
    assert h.retired and h.con is not None and h.con.execute("SELECT 1").fetchone() == (1,)
    with h.lock:
        h.users -= 1
        h.close_if_idle()
    assert h.con is None
    assert C.meta(C.connect_query())["source"] == "atlas.db"
    r.close()


def test_failed_check_keeps_old_build():
    before = C.meta(C.connect_query())["build_id"]
    real = B.check
    B.check = lambda *a, **k: ["forced failure"]
    try:
        info = B.build(parity="off")
    finally:
        B.check = real
    assert not info["swapped"] and info["fails"] == ["forced failure"]
    assert C.meta(C.connect_query())["build_id"] == before
    assert not list(C.graph_dir().glob(f"graph.{info['build_id']}.db"))


def test_refuses_live_store_without_snapshot():
    live = B._live_paths()[0]
    if not live.exists():
        return
    try:
        B.build(src=live, snapshot_first=False, swap=False)
    except SystemExit as e:
        assert "refused" in str(e)
    else:
        raise AssertionError("built straight from a live store")


def test_rings_cover_radius():
    """The cell disk drawn for a radius holds every point within it (read.rings_for), at the radii the ask uses."""
    import h3
    import math
    import random
    rnd = random.Random(3)
    for radius in (500, 1000, 1609, 4828, 7000):
        k = R.rings_for(radius)
        for _ in range(200):
            lat, lon = 40.7 + rnd.random() * 0.1, -74.0 + rnd.random() * 0.1
            disk = set(R.h3_disk(lat, lon, k))
            b = rnd.random() * 2 * math.pi
            d = radius * 0.999
            la = lat + d * math.cos(b) / 111_000
            lo = lon + d * math.sin(b) / (111_000 * math.cos(math.radians(lat)))
            assert h3.latlng_to_cell(la, lo, 8) in disk, (radius, k)


def test_slots():
    assert B.slots({"days": [4], "start_time": "22:00", "end_time": "02:00"}) == [(4, 1320, 1440, 1, 1), (5, 0, 120, 1, 1)]
    assert B.slots({"days": None, "start_time": None, "end_time": None})[0] == (0, 0, 1440, 0, 0)


if __name__ == "__main__":
    tests = [v for k, v in list(globals().items()) if k.startswith("test_") and callable(v)]
    for t in tests:
        t()
        print("ok", t.__name__)
    print(f"{len(tests)} passed")
