#!/usr/bin/env python3
"""The venue's H3 cell and the Location objects (graph plan PR 19, docs/GRAPH-ARCHITECTURE.md section 3.1).
Offline: a temp store.

  .venv/bin/python tests/atlas/test_h3_location.py        (plain asserts; pytest is not required)
"""
import _nomodel  # noqa: F401  first: no test reaches a model (tests/atlas/_nomodel.py)
import os
import re
import sqlite3
import sys
import tempfile
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TMP = Path(tempfile.mkdtemp(prefix="atlas-h3-test-"))
os.environ["DEALFINDER_ATLAS_DB"] = str(TMP / "atlas.db")
os.environ["ATLAS_REST_FILE"] = str(TMP / "rests.json")
os.environ["ATLAS_OSM_EXTRACT"] = "0"
os.environ.pop("DEALFINDER_PUBLIC", None)
sys.path.insert(0, str(ROOT))

import h3  # noqa: E402

from dealfinder.atlas import objects as O, store, venues as V  # noqa: E402

LAT, LON = 32.7483, -117.1300          # North Park, San Diego
T1 = "2026-12-01T00:00:00+00:00"


def _plant() -> dict:
    con = store.connect()
    if con.execute("SELECT 1 FROM venues WHERE venue_id = 'node/1'").fetchone():
        return {"deal": con.execute("SELECT deal_id FROM deals WHERE venue_id = 'node/1'").fetchone()[0],
                "held": con.execute("SELECT deal_id FROM deals WHERE venue_id = 'node/2'").fetchone()[0]}
    con.execute("INSERT INTO brands (brand_key, name, domains, n_venues) VALUES ('tacoco', 'Taco Co', '[]', 1)")
    for vid, name, brand, lat, lon in (("node/1", "Taco Co North Park", "tacoco", LAT, LON),
                                       ("node/2", "Corner Bar", None, LAT + 0.0005, LON),
                                       ("node/3", "Far Cafe", None, 40.75, -73.98)):
        # written the way older code and the test fixtures write: no h3 (NULL until filled)
        con.execute("INSERT INTO venues (venue_id, name, norm_name, brand_key, amenity, lat, lon, cell, source, "
                    "fetched_at) VALUES (?, ?, ?, ?, 'restaurant', ?, ?, ?, 'osm', ?)",
                    (vid, name, name.lower(), brand, lat, lon, store.cell_of(lat, lon), T1))
    ev = [{"url": "https://taco.example/hh", "host": "taco.example", "kind": "venue_site", "quote": "$2 tacos",
           "page_confirmed": 1}]
    did = store.upsert_deal(con, {"scope": "venue", "venue_id": "node/1", "trust": "confirmed", "price": 2.0,
                                  "title": "$2 tacos Tuesday", "deal_type": "price_point", "days": [1]},
                            {"basis": ["price_point"]}, ev)
    held = store.upsert_deal(con, {"scope": "venue", "venue_id": "node/2", "trust": "confirmed", "price": 4.0,
                                   "title": "$4 pints", "deal_type": "price_point", "days": [2]},
                             {"basis": ["price_point"]},
                             [{"url": "https://corner.example/secret", "host": "corner.example", "kind": "venue_site",
                               "quote": "$4 pints", "page_confirmed": 1}])
    con.execute("INSERT INTO deal_override (at, deal_id, venue_id, status, reason, by) VALUES (?, ?, 'node/2', "
                "'rejected', 'not an offer', 'owner')", (T1, held))
    con.execute("UPDATE deals SET status = 'rejected' WHERE deal_id = ?", (held,))
    con.execute("INSERT INTO chain_offer (offer_id, brand_key, title, status, confidence, sources, checked_at) VALUES "
                "('co1', 'tacoco', '$1 churro', 'active', 'high', '[]', ?)", (T1,))
    con.execute("INSERT INTO page_snapshot (hash, text, chars, url, at) VALUES ('h1', x'00', 10, 'https://taco.example/hh', ?)",
                (T1,))
    con.execute("INSERT INTO page_read (url, hash, owner, read_at, first_read, job, chars) VALUES "
                "('https://taco.example/hh', 'h1', 'node/1', ?, ?, 'refresh', 10)", (T1, T1))
    con.execute("INSERT INTO site_page (url, site, role, venue_id, src, status) VALUES "
                "('https://taco.example/', 'taco.example', 'home', 'node/1', 'identity', 'ok')")
    con.execute("INSERT INTO page_watch (url, scope, owner, outcome, checked_at) VALUES "
                "('https://taco.example/hh', 'venue', 'node/1', 'unchanged_hash', ?)", (T1,))
    con.execute("INSERT INTO onboarded_area (area_key, name, source, bbox, status, venues, last_run_at) VALUES "
                "('census:1', 'San Diego, CA', 'Census', ?, 'partial', 2, ?)",
                (f"[{LAT - 0.01}, {LON - 0.01}, {LAT + 0.01}, {LON + 0.01}]", T1))
    con.commit()
    return {"deal": did, "held": held}


def test_h3_cell():
    c = store.h3_cell(LAT, LON)
    assert c == h3.latlng_to_cell(LAT, LON, 8) and h3.get_resolution(c) == store.H3_RES == 8
    assert store.h3_cell(LAT, LON, 6) == h3.cell_to_parent(c, 6)
    for bad in ((None, LON), (LAT, None), ("x", 1), (91, 0), (0, 181), (float("nan"), 0)):
        assert store.h3_cell(*bad) is None, bad
    assert store.h3_cell("32.7483", "-117.13") == c            # stored strings are read as numbers


def test_writers_set_h3():
    con = store.connect()
    row = V._row_from_element({"type": "node", "id": 9, "lat": LAT, "lon": LON,
                               "tags": {"name": "Taco Spot", "amenity": "restaurant"}}, T1)
    con.execute(V._INSERT, [row[c] for c in V._COLS])
    assert store.set_h3(con, ["node/9", "node/none"]) == 1 and store.set_h3(con, ["node/9"]) == 0
    assert con.execute("SELECT h3 FROM venues WHERE venue_id='node/9'").fetchone()[0] == store.h3_cell(LAT, LON)
    # an INSERT OR IGNORE that kept the older row: the cell is the stored point's, not the ignored one's
    con.execute(V._INSERT.replace("INSERT OR REPLACE", "INSERT OR IGNORE"),
                [{**row, "lat": 40.75, "lon": -73.98}[c] for c in V._COLS])
    store.set_h3(con, ["node/9"])
    assert con.execute("SELECT h3 FROM venues WHERE venue_id='node/9'").fetchone()[0] == store.h3_cell(LAT, LON)
    con.execute("DELETE FROM venues WHERE venue_id='node/9'")
    con.commit()
    # every place that inserts a venue row sets its cell in the next statements
    for mod in ("venues.py", "layers.py"):
        lines = (ROOT / "dealfinder" / "atlas" / mod).read_text().splitlines()
        for i, ln in enumerate(lines):
            if "con.execute" in ln and ("_INSERT" in ln or "INTO venues (" in ln):
                assert any("store.set_h3(" in x or "store.h3_cell(" in x for x in lines[i + 1:i + 4]), \
                    f"{mod}:{i + 1} writes a venue without its h3"


def test_backfill_and_migration():
    _plant()
    con = store.connect()
    assert con.execute("SELECT COUNT(*) FROM venues WHERE h3 IS NULL").fetchone()[0] == 3
    assert "venues_h3" in {r[1] for r in con.execute("PRAGMA index_list(venues)")}
    got = store.fill_h3(con, batch=2)
    assert got == {"filled": 3, "fixed": 0, "unlocatable": 0, "left": 0}, got
    assert store.fill_h3(con) == {"filled": 0, "fixed": 0, "unlocatable": 0, "left": 0}
    con.execute("UPDATE venues SET h3 = 'stale' WHERE venue_id = 'node/3'")
    con.commit()
    assert store.fill_h3(con)["fixed"] == 1
    # an older store without the column gets it on connect, NULL until filled
    old = TMP / "old.db"
    with closing(sqlite3.connect(old)) as o:
        pre = re.sub(r",\s*h3 TEXT\);[^\n]*", ");", store.SCHEMA, count=1)       # the schema before PR 19
        assert "h3 TEXT" not in pre.split("CREATE INDEX IF NOT EXISTS venues_latlon")[0]
        o.executescript(pre)
        o.execute("INSERT INTO venues (venue_id, name, lat, lon, cell) VALUES ('node/9', 'Old', ?, ?, 'x')", (LAT, LON))
        o.commit()
    # read-only before the migration: Location is empty and Venue.h3 is null, nothing fails
    with closing(O.connect_ro(old)) as ro:
        assert O.get(ro, "Venue", "node/9")["properties"]["h3"] is None
        assert ro.execute("SELECT COUNT(*) FROM o_location").fetchone()[0] == 0
        assert O.linked(ro, "Venue", "node/9", "located_in") == []
    prev = store.DB
    try:
        store.DB = old
        store._local.con = None
        c2 = store.connect()
        assert c2.execute("SELECT h3 FROM venues").fetchone()[0] is None
        assert store.fill_h3(c2)["filled"] == 1
        assert c2.execute("SELECT h3 FROM venues").fetchone()[0] == store.h3_cell(LAT, LON)
        c2.close()
    finally:
        store.DB = prev
        store._local.con = None


def test_location_objects():
    p = _plant()
    store.fill_h3(store.connect())
    cell = store.h3_cell(LAT, LON)
    with closing(O.connect_ro()) as con:
        assert O.problems(con) == [], O.problems(con)
        loc = O.get(con, "Location", cell)
        assert loc["properties"]["venues"] == 2 and loc["properties"]["resolution"] == 8
        assert loc["properties"]["city_cell"] == h3.cell_to_parent(cell, 6)
        assert abs(loc["properties"]["lat"] - LAT) < 0.01 and abs(loc["properties"]["lon"] - LON) < 0.01
        assert O.get(con, "Venue", "node/1")["properties"]["h3"] == cell
        assert [x["key"] for x in O.linked(con, "Venue", "node/1", "located_in")] == [[cell]]
        assert [x["key"] for x in O.linked(con, "Location", cell, "located_in")] == [["node/1"], ["node/2"]]
        assert [x["key"] for x in O.linked(con, "Deal", p["deal"], "deal_located_in")] == [[cell]]
        co = O.linked(con, "ChainOffer", "co1", "chain_offer_located_in")
        assert [x["key"] for x in co] == [[cell]] and co[0]["link"] == {"branches": 1}
        ev = O.linked(con, "Evidence", (p["deal"], "https://taco.example/hh"), "evidence_located_in")
        assert [x["key"] for x in ev] == [[cell]]
        assert [x["key"] for x in O.linked(con, "PageSnapshot", "h1", "page_located_in")] == [[cell]]
        assert [x["key"] for x in O.linked(con, "Area", "census:1", "area_cell")] == [[cell]]
        sd = O.get(con, "Place", "CA/San Diego")
        assert sd and sd["properties"]["state"] == "CA" and sd["properties"]["centre_cell"]
        assert cell in [x["key"][0] for x in O.linked(con, "Place", "CA/San Diego", "place_cell", limit=500)]
        far = store.h3_cell(40.75, -73.98)
        assert far not in [x["key"][0] for x in O.linked(con, "Place", "CA/San Diego", "place_cell", limit=500)]
        # the page tables are objects now, linked to their venue and snapshot
        assert [x["key"] for x in O.linked(con, "PageRead", ("https://taco.example/hh", "h1"), "read_for")] == [["node/1"]]
        assert [x["key"] for x in O.linked(con, "PageRead", ("https://taco.example/hh", "h1"), "read_as")] == [["h1"]]
        assert [x["key"] for x in O.linked(con, "SitePage", "https://taco.example/", "site_page_of")] == [["node/1"]]
        assert [x["key"] for x in O.linked(con, "WatchedPage", "https://taco.example/hh", "watches_venue")] == [["node/1"]]


def test_get_object_location():
    p = _plant()
    store.fill_h3(store.connect())
    cell = store.h3_cell(LAT, LON)
    d = O.get_object("Deal", p["deal"], public=True)
    assert d["location"] == {"ref": {"type": "Location", "id": cell}, "cell": cell,
                             "city_cell": h3.cell_to_parent(cell, 6), "region_cell": h3.cell_to_parent(cell, 4)}
    assert any(l["link"] == "deal_located_in" and l["objects"][0]["ref"] == {"type": "Location", "id": cell}
               for l in d["links"])
    assert O.get_object("Venue", "node/1", public=True)["location"]["cell"] == cell
    loc = O.get_object("Location", cell, public=True)
    links = {(l["link"], l["direction"]): l for l in loc["links"]}
    assert [o["ref"]["id"] for o in links["located_in", "in"]["objects"]] == ["node/1", "node/2"]
    # a held (rejected) deal and its page are not listed from its cell
    assert [o["ref"]["id"] for o in links["deal_located_in", "in"]["objects"]] == [p["deal"]]
    ev = [o["ref"]["id"] for o in links["evidence_located_in", "in"]["objects"]]
    assert ev == [f"{p['deal']}:https://taco.example/hh"] and not any("secret" in e for e in ev), ev
    assert ("page_located_in", "in") not in links          # PageSnapshot is not public
    # a chain offer's cells are not listed country-wide from the offer
    co = {(l["link"], l["direction"]): l for l in O.get_object("ChainOffer", "co1", public=True)["links"]}
    assert co["chain_offer_located_in", "out"]["objects"] == [] and co["chain_offer_located_in", "out"]["not_listed"]
    try:
        O.get_object("PageRead", "https://taco.example/hh:h1", public=True)
        raise AssertionError("PageRead served on a public server")
    except ValueError:
        pass


def test_location_reads_stay_on_indexes():
    """(review of #205) A dense cell inside big places: get_object(Location) and both directions of place_cell answer
    in milliseconds (the first place_cell scanned all 32k places for every venue of the cell: 11-28 s), and the plans
    read venues by venues_h3 / venues_latlon and places by the R*Tree, never a scan of every place."""
    import time
    con = store.connect()
    lat, lon = 40.7580, -73.9855                     # Times Square: inside New York and its neighbours' circles
    rows = [(f"node/ts{i}", f"Spot {i}", f"spot {i}", "restaurant", lat + (i % 40) * 0.00004, lon + (i // 40) * 0.00004,
             store.cell_of(lat, lon), "osm", T1) for i in range(1500)]
    con.executemany("INSERT OR IGNORE INTO venues (venue_id, name, norm_name, amenity, lat, lon, cell, source, fetched_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?)", rows)
    store.set_h3(con, [r[0] for r in rows])
    con.commit()
    cell = store.h3_cell(lat, lon)
    with closing(O.connect_ro()) as ro:
        t = time.monotonic()
        places = [x["key"][0] for x in O.linked(ro, "Location", cell, "place_cell", limit=50)]
        back_s = time.monotonic() - t
        assert "NY/New York" in places and back_s < 0.5, (places, back_s)
        t = time.monotonic()
        assert cell in [x["key"][0] for x in O.linked(ro, "Place", "NY/New York", "place_cell", limit=500)]
        assert time.monotonic() - t < 1.0
        plan_in = " | ".join(r[3] for r in ro.execute("EXPLAIN QUERY PLAN SELECT * FROM l_place_cell_in WHERE dst_cell=?",
                                                      (cell,)))
        assert "venues_h3" in plan_in and "VIRTUAL TABLE" in plan_in and "SCAN p" not in plan_in, plan_in
        plan_out = " | ".join(r[3] for r in ro.execute("EXPLAIN QUERY PLAN SELECT * FROM l_place_cell WHERE src_place_id=?",
                                                       ("NY/New York",)))
        assert "SCAN p" not in plan_out and "SCAN v" not in plan_out, plan_out
    O.get_object("Location", cell, public=True)                       # warm the serving read once
    t = time.monotonic()
    got = O.get_object("Location", cell, public=True)
    took = time.monotonic() - t
    assert took < 1.5 and got["properties"]["venues"] >= 500, (took, got["properties"]["venues"])
    con.execute("DELETE FROM venues WHERE venue_id LIKE 'node/ts%'")
    con.commit()


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    failed = 0
    for t in tests:
        try:
            t()
            print(f"PASS {t.__name__}")
        except Exception:  # noqa: BLE001
            failed += 1
            import traceback
            print(f"FAIL {t.__name__}")
            traceback.print_exc()
    print(f"{len(tests) - failed}/{len(tests)} passed")
    sys.exit(1 if failed else 0)
