"""Offline tests for `jobs onboard` (dealfinder/atlas/onboard.py).

No network, no LLM: the map comes from a small local OSM extract written here, Overture from a cached block file in a
temporary folder, and the site reader (discover.read_venue_sites) is replaced by a fake that stores one deal. Each run
uses its own temporary atlas DB and lock directory; data/atlas.db and data/.morning.lock are never touched.

    .venv/bin/python tests/atlas/test_onboard.py
"""
import _nomodel  # noqa: F401  (review of #81) first: no test reaches a model (tests/atlas/_nomodel.py)
import io
import json
import os
import struct
import sys
import time
import tempfile
import zipfile
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TMP = Path(tempfile.mkdtemp(prefix="atlas_onboard_"))
os.environ["DEALFINDER_ATLAS_DB"] = str(TMP / "atlas0.db")
os.environ["ATLAS_REST_FILE"] = str(TMP / "rests.json")
os.environ["ATLAS_VENUE_LAYERS"] = "0"
os.environ["ATLAS_MORNING_LOCK"] = str(TMP / ".morning.lock")
os.environ["ATLAS_OSM_EXTRACT"] = str(TMP / "extract.sqlite")
os.environ.pop("DEALFINDER_PUBLIC", None)
sys.path.insert(0, str(ROOT))

from dealfinder.atlas import discover, layers, onboard, refresh, store, venues as V  # noqa: E402

# (review of #57) area labels (discover._area_label -> venues._nominatim) never reach the public Nominatim from a test:
# these tests made a real reverse-geocode request before (caught by a socket guard on 2026-11-23)
from dealfinder.atlas import venues as _venues  # noqa: E402


def _no_nominatim(*a, **k):
    raise OSError("no network in tests")


_venues._nominatim = _no_nominatim

layers.CACHE = TMP / "venue_layers"
layers.CACHE.mkdir()
SQUARE = [[-117.20, 32.70], [-117.14, 32.70], [-117.14, 32.76], [-117.20, 32.76], [-117.20, 32.70]]
ELEMENTS = [  # (type, id, lat, lon, tags)
    ("node", 1, 32.72, -117.17, {"amenity": "bar", "name": "Harbor Tap", "website": "https://harbortap.example/"}),
    ("node", 2, 32.73, -117.16, {"amenity": "cafe", "name": "Quiet Cafe"}),
    ("node", 3, 32.725, -117.165, {"amenity": "cafe", "name": "Starbucks", "brand": "Starbucks"}),
    ("node", 4, 32.80, -117.17, {"amenity": "bar", "name": "Outside Pub", "website": "https://outsidepub.example/"}),
    ("node", 5, 32.74, -117.15, {"amenity": "restaurant", "name": "Done Grill", "website": "https://donegrill.example/"}),
]
V.write_extract(os.environ["ATLAS_OSM_EXTRACT"], ELEMENTS, [[(-118.0, 32.0), (-116.0, 32.0), (-116.0, 34.0), (-118.0, 34.0)]],
                source="test", osm_date=store.now_iso())
_n = [0]


def fresh_db():
    _n[0] += 1
    store.DB = TMP / f"atlas{_n[0]}.db"
    onboard._NATIONAL.clear()
    con = store.connect()
    # Done Grill's site was screened last week: never read again
    from dealfinder.atlas import watch
    watch.save(con, "https://donegrill.example/", "venue", "node/5", "screened_none",
               {"checked_at": store.now_iso(), "status": 200, "error": "no_offers"}, None)
    con.commit()
    return con


def overture_cache():
    feats = [("ovt1", "Quiet Cafe", 32.73, -117.16, 0.9, "cafe", "https://quietcafe.example/"),
             ("ovt2", "Fresh Poke", 32.745, -117.185, 0.99, "restaurant", "https://freshpoke.example/")]
    lines = [json.dumps({"type": "Feature", "id": i, "geometry": {"type": "Point", "coordinates": [lon, lat]},
                         "properties": {"names": {"primary": n}, "confidence": c, "operating_status": "open",
                                        "taxonomy": {"hierarchy": ["food_and_drink", cat]}, "basic_category": cat,
                                        "websites": [w], "sources": [{"dataset": "meta", "license": "CDLA"}]}})
             for i, n, lat, lon, c, cat, w in feats]
    area = onboard.Area([SQUARE], "Square", "test:sq", "test")
    for t in area.tiles():
        s, w, n, e = layers.region_of(t)
        (layers.CACHE / f"overture_food_2026-11-18.0_{s}_{w}_{n}_{e}.geojsonseq").write_text("\n".join(lines) + "\n")


def test_names_bboxes_and_files():
    assert onboard.parse_name("San Diego, CA") == ("san diego", "CA")
    assert onboard.parse_name("CA San Diego") == ("san diego", "CA")
    assert onboard.parse_name("San Diego CA") == ("san diego", "CA")
    assert onboard.parse_name("New York") == ("new york", None)
    a = onboard.resolve("San Diego, CA", fetch=False)
    assert a.key == "census:0666000" and a.circle["radius_km"] == 14.95 and a.slug == "san-diego-ca"
    assert a.contains(32.8328, -117.2713), "La Jolla is inside the city boundary"
    assert not a.in_circle(32.8328, -117.2713), "... and outside the old screen circle"
    assert onboard.resolve("new york city", fetch=False).key == "census:3651000"
    b = onboard.resolve("32.7,-117.2,32.76,-117.14")
    assert b.key.startswith("bbox:") and b.contains(32.73, -117.17) and not b.contains(32.8, -117.17)
    gj = TMP / "sq.geojson"
    gj.write_text(json.dumps({"type": "FeatureCollection", "features": [
        {"type": "Feature", "geometry": {"type": "Polygon", "coordinates": [SQUARE]}}]}))
    f = onboard.resolve(str(gj))
    assert f.key.startswith("file:") and f.contains(32.73, -117.17)
    poly = TMP / "sq.poly"
    poly.write_text("sq\n1\n" + "".join(f"  {x} {y}\n" for x, y in SQUARE) + "END\nEND\n")
    assert onboard.resolve(str(poly)).contains(32.73, -117.17)
    real = onboard._bundled
    onboard._bundled = lambda: {"1": {"name": "Springfield", "state": "IL", "census_name": "Springfield city", "rings": [SQUARE]},
                                "2": {"name": "Springfield", "state": "MO", "census_name": "Springfield city", "rings": [SQUARE]}}
    try:
        for bad in ("Springfield", "Nowhere"):
            try:
                onboard.resolve(bad, fetch=False)
                raise AssertionError(bad)
            except ValueError:
                pass
        assert onboard.resolve("Springfield, MO", fetch=False).key == "census:2"
        try:
            onboard.resolve("Nowhere, MO", fetch=False)       # not bundled, and a dry run never downloads
            raise AssertionError("downloaded")
        except (FileNotFoundError, ValueError):   # no cached state file, or (state file cached by an onboarding) no such place
            pass
    finally:
        onboard._bundled = real


def test_area_holes_and_tiles():
    outer = [[0.0, 0.0], [0.3, 0.0], [0.3, 0.3], [0.0, 0.3]]
    hole = [[0.1, 0.1], [0.2, 0.1], [0.2, 0.2], [0.1, 0.2]]
    a = onboard.Area([outer, hole], "Donut", "test:d", "test")
    assert a.contains(0.05, 0.05) and not a.contains(0.15, 0.15) and not a.contains(0.35, 0.05)
    ts = set(a.tiles())
    assert V.tile_of(0.05, 0.05) in ts and V.tile_of(0.105, 0.105) in ts, "a hole's edge tiles stay"
    assert V.tile_of(0.15, 0.15) not in ts, "a tile wholly inside the hole is not the area's"
    assert V.tile_of(0.5, 0.5) not in ts and len(ts) <= 11 * 11


def _shapefile(records) -> bytes:
    """A zip holding a polygon .shp and its .dbf (the Census file's layout)."""
    shp = io.BytesIO()
    shp.write(b"\0" * 100)
    for i, (_, rings) in enumerate(records, 1):
        pts = [p for r in rings for p in r]
        parts, k = [], 0
        for r in rings:
            parts.append(k)
            k += len(r)
        body = struct.pack("<i4d2i", 5, 0, 0, 0, 0, len(rings), len(pts)) + struct.pack(f"<{len(parts)}i", *parts) + \
            b"".join(struct.pack("<2d", x, y) for x, y in pts)
        shp.write(struct.pack(">2i", i, len(body) // 2) + body)
    fields = [("NAME", 40), ("NAMELSAD", 50), ("STUSPS", 2), ("GEOID", 7), ("ALAND", 14)]
    rlen = 1 + sum(n for _, n in fields)
    head = struct.pack("<B3BIHH20x", 3, 124, 11, 20, len(records), 32 + 32 * len(fields) + 1, rlen)
    desc = b"".join(name.encode().ljust(11, b"\0") + b"C" + b"\0" * 4 + bytes([n]) + b"\0" * 15 for name, n in fields)
    recs = b"".join(b" " + b"".join(str(d[name]).encode().ljust(n)[:n] for name, n in fields) for d, _ in records)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("cb_test.shp", shp.getvalue())
        z.writestr("cb_test.dbf", head + desc + b"\x0d" + recs)
    return buf.getvalue()


def test_census_reader_for_any_place():
    sq = [(x, y) for x, y in SQUARE]
    big = [(-118.0, 33.0), (-117.0, 33.0), (-117.0, 34.0), (-118.0, 34.0), (-118.0, 33.0)]
    path = TMP / "cb_test.zip"
    path.write_bytes(_shapefile([
        ({"NAME": "Testburg", "NAMELSAD": "Testburg city", "STUSPS": "CA", "GEOID": "0600001", "ALAND": 5}, [sq]),
        ({"NAME": "Testburg", "NAMELSAD": "Testburg CDP", "STUSPS": "CA", "GEOID": "0600002", "ALAND": 9}, [big]),
        ({"NAME": "Testburg", "NAMELSAD": "Testburg city", "STUSPS": "NV", "GEOID": "3200001", "ALAND": 5}, [sq])]))
    a = onboard.census_area("testburg", "CA", path=path)
    assert a.key == "census:0600002" and a.name == "Testburg, CA", "two of one name: the larger land area"
    assert onboard.census_area(onboard._norm("Testburg city"), "NV", path=path).key == "census:3200001"
    assert a.contains(33.5, -117.5)


def test_stop_time_and_the_morning_lock():
    at = lambda h, m: datetime(2026, 11, 20, h, m)  # noqa: E731
    assert onboard.until_stop("02:40", at(23, 40)) == 3 * 3600
    assert onboard.until_stop("02:40", at(2, 50)) == 0 and onboard.until_stop("02:40", at(5, 30)) == 0
    assert onboard.until_stop("02:40", at(6, 0)) == (20 * 60 + 40) * 60
    assert onboard.until_stop("none") is None
    con = fresh_db()
    with onboard.morning_lock(con):
        assert (onboard.LOCK / "pid").read_text() == str(os.getpid())
        try:
            with onboard.morning_lock(con):
                raise AssertionError("two holders")
        except onboard.Busy:
            pass
    assert not onboard.LOCK.exists()
    onboard.LOCK.mkdir()
    (onboard.LOCK / "pid").write_text("99999999")              # a dead holder: taken over
    with onboard.morning_lock(con):
        pass
    con.execute("INSERT INTO meta VALUES ('refresh:lock', ?)", (json.dumps({"at": store.now_iso(), "pid": 1}),))
    con.commit()
    try:
        with onboard.morning_lock(con):
            raise AssertionError("ran beside a refresh")
    except onboard.Busy:
        pass


def test_dry_run_counts_and_fetches_nothing():
    con = fresh_db()
    overture_cache()
    area = onboard.Area([SQUARE], "Square", "test:sq", "test", circle={"lat": 32.72, "lon": -117.17, "radius_km": 1.0})
    real = (discover.read_venue_sites, layers.overture_file, onboard.census_file)

    def boom(*a, **k):
        raise AssertionError("a dry run fetched")
    discover.read_venue_sites = layers.overture_file = onboard.census_file = boom
    try:
        p = onboard.plan(area, con)
    finally:
        discover.read_venue_sites, layers.overture_file, onboard.census_file = real
    assert p["tiles_loaded"] == 0 and p["preview"]["overture_blocks_missing"] == 0, p
    assert p["venues"] == 5 and p["chain_branches"] == 1 and p["independent"] == 4, p      # + Fresh Poke, - Outside Pub
    assert p["website_by_source"] == {"osm": 2, "overture": 2} and p["no_website"] == 0, p
    assert p["sites"] == 4 and p["sites_screened"] == 1 and p["sites_new"] == 3, p
    assert p["sites_new_in_old_circle"] == 1 and p["sites_new_outside_old_circle"] == 2, p
    assert p["estimate"]["sites"] == 3 and p["estimate"]["requests"] == 16, p
    assert con.execute("SELECT COUNT(*) FROM venues").fetchone()[0] == 0, "a dry run writes nothing"
    assert con.execute("SELECT COUNT(*) FROM onboarded_area").fetchone()[0] == 0


def test_review62_queue_dry_run_is_a_dry_run():
    """(review of #62) `jobs onboard --queue FILE --dry-run` ran the whole queue for real (the flag was dropped on the
    queue path): on a DB copy with the network blocked it screened 12 cities' sites. Now each area's own dry run."""
    import argparse
    con = fresh_db()
    overture_cache()
    gj = TMP / "square_dry.geojson"
    gj.write_text(json.dumps({"type": "Polygon", "coordinates": [SQUARE]}))
    q = TMP / "queue_dry.txt"
    q.write_text(f"# test\n{gj}\n")
    real = (discover.read_venue_sites, layers.overture_file, onboard.census_file, onboard.run_queue)

    def boom(*a, **k):
        raise AssertionError("a dry run fetched or ran the queue")
    discover.read_venue_sites = layers.overture_file = onboard.census_file = onboard.run_queue = boom
    ap = argparse.ArgumentParser()
    onboard.add_parser(ap.add_subparsers(dest="cmd"))
    try:
        assert onboard.cli(ap.parse_args(["onboard", "--queue", str(q), "--dry-run"])) == 0
    finally:
        discover.read_venue_sites, layers.overture_file, onboard.census_file, onboard.run_queue = real
    assert con.execute("SELECT COUNT(*) FROM venues").fetchone()[0] == 0, "a dry run writes nothing"
    assert con.execute("SELECT COUNT(*) FROM onboarded_area").fetchone()[0] == 0
    assert not onboard.LOCK.exists()


CALLS: list = []


def fake_read(venue_ids, key, today, now, label, centre, wall_s=40.0, check_wall_s=None, parallel=1, sites_out=None,
              deep=False):
    """One site per venue; Harbor Tap states a happy hour (stored, page enrolled), the rest nothing."""
    con = store.connect()
    CALLS.append({"ids": list(venue_ids), "deep": deep, "key": key, "locked": onboard.LOCK.is_dir()})
    res = {"sites": 0, "deal_ids": [], "calls": 0, "cost_usd": 0.0, "n_stored": 0}
    for vid in venue_ids:
        url = con.execute("SELECT website FROM venues WHERE venue_id=?", (vid,)).fetchone()[0]
        res["sites"] += 1
        if "harbortap" in url:
            hh = "https://harbortap.example/happy-hour"
            con.execute("INSERT INTO deals (deal_id, scope, venue_id, title, deal_type, days, start_time, end_time, trust, "
                        "status, first_seen, last_checked, last_confirmed, found_by) VALUES ('hd1', 'venue', ?, "
                        "'Happy hour Mon-Fri 4-6pm: $5 drafts', 'happy_hour', '[0,1,2,3,4]', '16:00', '18:00', 'confirmed', "
                        "'active', ?, ?, ?, ?)", (vid, today, today, today, key))
            con.execute("INSERT INTO evidence (deal_id, url, host, kind, quote, page_confirmed, checked_at) VALUES "
                        "('hd1', ?, 'harbortap.example', 'venue_site', 'happy hour mon-fri 4-6pm $5 drafts', 1, ?)",
                        (hh, today))
            con.commit()
            from dealfinder import livefetch as lf      # (the reader keeps the pages it read in livefetch.CACHE)
            lf.CACHE.put(lf.Page(hh, 200, hh, "<html><body><h1>Harbor Tap</h1><p>Happy hour Mon-Fri 4-6pm: $5 drafts"
                                 "</p></body></html>", time.time(), 0.0, content_type="text/html"))
            res.update(deal_ids=["hd1"], calls=1, cost_usd=0.004, n_stored=1)
            sites_out.append({"url": url, "venue_ids": [vid], "code": "d", "error": None, "unusable": None,
                              "pages_seen": [(url, "h1", 900, []), (hh, "h2", 400, [])],
                              "pages": [{"url": hh, "stated": 1, "covered": 1}]})
        else:
            sites_out.append({"url": url, "venue_ids": [vid], "code": "n", "error": None, "unusable": None,
                              "pages_seen": [(url, "h3", 700, [])], "pages": []})
    return res


def test_onboard_end_to_end_resumable_and_idempotent():
    con = fresh_db()
    gj = TMP / "square.geojson"
    gj.write_text(json.dumps({"type": "Polygon", "coordinates": [SQUARE]}))
    real = discover.read_venue_sites
    discover.read_venue_sites = fake_read
    CALLS.clear()
    try:
        out = onboard.run(str(gj), stop_at="none", report_dir=str(TMP / "reports"), usd=1.0,
                          save_pages=str(TMP / "pages.sqlite"))
        assert not out.get("error"), out
        import sqlite3
        kept = sqlite3.connect(TMP / "pages.sqlite").execute("SELECT url, text FROM page").fetchall()
        assert len(kept) == 1 and kept[0][0] == "https://harbortap.example/happy-hour" and \
            "happy hour mon-fri 4-6pm" in kept[0][1], "the cited page's text, from the reader's cache"
        assert len(CALLS) == 1 and CALLS[0]["ids"] == ["node/1"] and CALLS[0]["deep"] and CALLS[0]["locked"], CALLS
        assert CALLS[0]["key"] == "screen:onboard-square", CALLS
        assert not onboard.LOCK.exists(), "the lock is released"
        assert out["before"]["sites_new"] == 1 and out["after"]["sites_new"] == 0 and out["status"] == "complete", out
        assert out["deals_new"] == 1 and sum(out["deals_new_by_tier"].values()) == 1 and "none" not in out["deals_new_by_tier"]
        assert out["offer_sites"] == 1 and out["screen"]["sites_read"] == 1 and out["screen"]["llm_calls"] == 1, out
        assert out["ledger_usd"] == 0.004 and out["ledger_key"] == "onboard:square", out
        rr = con.execute("SELECT url, blocked FROM deal_refresh WHERE deal_id='hd1'").fetchone()
        assert rr and rr[0] == "https://harbortap.example/happy-hour" and rr[1] is None, "a refresh link per deal"
        assert {r[0] for r in con.execute("SELECT url FROM page_watch WHERE outcome != 'screened_none'")} >= \
            {"https://harbortap.example/", "https://harbortap.example/happy-hour"}
        text = Path(out["report"]).read_text()
        assert out["report"].endswith(f"onboard-square-{out['started'][:10]}.md") and "Onboarding square" in text
        assert "website by source" in text and "Refusals by status and host" in text and "ledger" in text, text
        row = dict(con.execute("SELECT * FROM onboarded_area").fetchone())
        assert row["status"] == "complete" and row["sites"] == 2 and row["screened"] == 2 and row["deals"] == 1, row
        areas = refresh.status(con)["areas"]
        assert areas and areas[0]["pages"] >= 2 and areas[0]["name"] == "square", areas
        assert "area square (complete)" in refresh.status_text(refresh.status(con))
        # again: nothing left to read, nothing fetched, the same counts
        again = onboard.run(str(gj), stop_at="none", report_dir=str(TMP / "reports"))
        assert len(CALLS) == 1 and again["deals_new"] == 0 and again["status"] == "complete", again
        assert con.execute("SELECT COUNT(*) FROM venues").fetchone()[0] == 4, "no venue twice"
        # the queue skips a complete area; a held lock stops everything
        q = TMP / "queue.txt"
        q.write_text(f"# overnight\n{gj}\n")
        assert onboard.run_queue(str(q), stop_at="none")["areas"][str(gj)] == {"skipped": "complete"}
        onboard.LOCK.mkdir()
        (onboard.LOCK / "pid").write_text(str(os.getpid()))
        assert "busy" in onboard.run(str(gj), stop_at="none").get("error", "")
        assert "busy" in onboard.run_queue(str(q), stop_at="none").get("error", "")
    finally:
        discover.read_venue_sites = real
        import shutil
        shutil.rmtree(onboard.LOCK, ignore_errors=True)


def test_max_sites_and_inside_the_morning_window():
    con = fresh_db()
    con.execute("DELETE FROM page_watch")      # Done Grill not screened this time
    con.commit()
    gj = TMP / "square2.geojson"
    gj.write_text(json.dumps({"type": "Polygon", "coordinates": [SQUARE]}))
    real = discover.read_venue_sites
    discover.read_venue_sites = fake_read
    CALLS.clear()
    try:
        out = onboard.run(str(gj), stop_at="none", max_sites=1, report_dir=str(TMP / "reports"))
        assert sum(len(c["ids"]) for c in CALLS) == 1 and out["status"] == "partial" and out["sites_left"] == 1, out
        assert CALLS[0]["ids"] == ["node/1"], "bars before restaurants"
        now = datetime.now()
        inside = f"{(now.hour - 1) % 24:02d}:{now.minute:02d}"
        assert "morning window" in onboard.run(str(gj), stop_at=inside).get("error", "")
        out = onboard.run(str(gj), stop_at="none", report_dir=str(TMP / "reports"))
        assert out["status"] == "complete" and [c["ids"] for c in CALLS][-1] == ["node/5"], CALLS
    finally:
        discover.read_venue_sites = real


def test_review_edge_buffer_takes_in_piers_not_the_next_city():
    """(review of #47) The Census file is clipped to the shoreline: NYC's piers sat outside New York."""
    ny = onboard.resolve("New York, NY", fetch=False)
    assert ny.edge_m == onboard.EDGE_M == 300
    for lat, lon, what in ((40.67675, -74.01904, "Red Hook Winery, Pier 41"), (40.70435, -74.00298, "Watermark Bar, Pier 15")):
        assert not ny.contains(lat, lon) and ny.covers(lat, lon), what
    assert not ny.covers(40.7178, -74.0431), "Jersey City, 2 km over the Hudson, is not New York's"
    assert ny.covers(40.7580, -73.9855), "Times Square"
    d = ny.edge_distance_m(40.67675, -74.01904, 300)
    assert d is not None and 0 < d <= 300, d
    sd = onboard.resolve("San Diego, CA", fetch=False)
    assert set(sd.tiles()) >= set(onboard.Area(sd.rings, "x", "x", "x").tiles()), "the buffer's tiles are mapped too"
    b = onboard.resolve("32.7,-117.2,32.76,-117.14")
    assert b.edge_m == 0 and not b.covers(32.7605, -117.17), "a bbox is taken as drawn"


def test_review_stop_time_in_real_seconds_across_dst():
    """(review of #47) On the spring-forward night a naive difference was an hour long: past the 03:00 morning job."""
    old = os.environ.get("TZ")
    os.environ["TZ"] = "America/Los_Angeles"
    time.tzset()
    try:
        assert onboard.until_stop("02:40", datetime(2026, 3, 8, 1, 0)) == 40 * 60, "02:40 does not exist: its earlier reading"
        assert onboard.until_stop("02:40", datetime(2026, 11, 1, 0, 40)) == 3 * 3600, "fall back: 01:00-02:00 twice"
        assert onboard.until_stop("02:40", datetime(2026, 11, 20, 23, 40)) == 3 * 3600
    finally:
        if old is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = old
        time.tzset()


def test_review_lock_takeover_only_from_a_gone_holder():
    import shutil
    con = fresh_db()
    shutil.rmtree(onboard.LOCK, ignore_errors=True)
    onboard.LOCK.mkdir()
    (onboard.LOCK / "pid").write_text("1")              # launchd: alive, another user's (PermissionError)
    try:
        with onboard.morning_lock(con):
            raise AssertionError("took a live holder's lock")
    except onboard.Busy:
        pass
    (onboard.LOCK / "pid").unlink()                       # mkdir done, PID not written yet: a holder starting up
    try:
        with onboard.morning_lock(con):
            raise AssertionError("took a lock being taken")
    except onboard.Busy:
        pass
    old = time.time() - 600
    os.utime(onboard.LOCK, (old, old))                     # ... ten minutes on, still no PID: abandoned
    with onboard.morning_lock(con):
        assert (onboard.LOCK / "pid").read_text() == str(os.getpid())
    assert not onboard.LOCK.exists()


def test_review_site_rule_drops_storefronts_and_link_pages():
    assert onboard._site("https://linktr.ee/harbortap") == (None, None)
    assert onboard._site("https://order.toasttab.com/online/harbor") == (None, None)
    assert onboard._site("https://www.doordash.com/store/harbor-1") == (None, None)
    assert onboard._site("http://harbor.square.site/") == (None, None)
    assert onboard._site("pizzaowner.com")[0] == "https://pizzaowner.com", "an own site whose name ends like a host"
    assert onboard._site("https://harbortap.example/")[1]


def test_review_deadline_counts_mapping_and_errors_are_recorded():
    con = fresh_db()
    con.execute("DELETE FROM page_watch")
    con.commit()
    gj = TMP / "square3.geojson"
    gj.write_text(json.dumps({"type": "Polygon", "coordinates": [SQUARE]}))
    area = onboard.resolve(str(gj))
    real = discover.read_venue_sites
    discover.read_venue_sites = fake_read
    CALLS.clear()
    try:
        out = onboard._onboard(con, area, 0, 1.0, False, time.monotonic() + 30, 2, 60, str(TMP / "reports"), lambda m: None)
        assert not CALLS and out["screen"]["stopped"] == "stop time (after mapping)" and out["status"] == "partial", out
        q = TMP / "queue3.txt"
        q.write_text(f"{gj}\n")
        assert onboard.run_queue(str(q), stop_at="none", usd=0)["stopped"] == "usd_cap" and not CALLS
        real_map = onboard.load_map
        onboard.load_map = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("extract gone"))
        try:
            onboard.run(str(gj), stop_at="none")
            raise AssertionError("no error")
        except RuntimeError:
            pass
        finally:
            onboard.load_map = real_map
        assert con.execute("SELECT status FROM onboarded_area WHERE area_key=?", (area.key,)).fetchone()[0] == "error"
        assert not onboard.LOCK.exists(), "released on an error"
    finally:
        discover.read_venue_sites = real


def test_a_screen_run_never_repeats_an_earlier_runs_stop_label():
    """(2026-11-26, op68) LA's onboarding read its pool to the end and printed "stopped: wall": the label was the
    11-25 run's, kept in the stored status (meta screen:<slug>) the screen resumes from."""
    from dealfinder.atlas import screen
    con = fresh_db()
    con.execute("INSERT OR REPLACE INTO meta VALUES ('screen:onboard-testville', ?)",
                (json.dumps({"city": "Testville", "stopped": "wall", "totals": {"sites_read": 3}}),))
    con.commit()
    out = screen.run(["Testville"], pools={"Testville": []}, slug="onboard-testville", wall_s=3600, usd_cap=1.0)
    assert "stopped" not in out["Testville"] and out["Testville"]["totals"]["sites_read"] == 3, out
    assert "stopped" not in screen.status("Testville", con, "onboard-testville")


if __name__ == "__main__":
    tests = [v for k, v in list(globals().items()) if k.startswith("test_") and callable(v)]
    failed = 0
    for t in tests:
        try:
            t()
            print(f"ok   {t.__name__}")
        except Exception:  # noqa: BLE001
            failed += 1
            import traceback
            print(f"FAIL {t.__name__}")
            traceback.print_exc()
    print(f"{len(tests) - failed}/{len(tests)} passed")
    sys.exit(1 if failed else 0)
