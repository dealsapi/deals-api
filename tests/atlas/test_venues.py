"""Offline unit tests for the Atlas map layer (dealfinder/atlas/venues.py).

No network: the Overpass and Nominatim calls are replaced, and any unpatched outbound call fails the test. Each test
runs on its own temporary atlas DB (DEALFINDER_ATLAS_DB); data/atlas.db is never touched. Venues are synthetic,
placed around made-up points.

    .venv/bin/python tests/atlas/test_venues.py
"""
import _nomodel  # noqa: F401  (review of #81) first: no test reaches a model (tests/atlas/_nomodel.py)
import gzip
import io
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TMP = Path(tempfile.mkdtemp(prefix="atlas_venues_"))
os.environ["DEALFINDER_ATLAS_DB"] = str(TMP / "atlas0.db")
os.environ["ATLAS_REST_FILE"] = os.path.join(os.path.dirname(os.environ["DEALFINDER_ATLAS_DB"]), "rests.json")  # never the machine's shared rests
os.environ["ATLAS_VENUE_LAYERS"] = "0"         # no automatic Overture runs on tile loads (their test turns them on)
os.environ["ATLAS_OSM_EXTRACT"] = "0"          # no local OSM extract (its test makes one)
os.environ.pop("DEALFINDER_PUBLIC", None)
sys.path.insert(0, str(ROOT))

from dealfinder.atlas import store  # noqa: E402
from dealfinder.atlas import venues as V  # noqa: E402

CALLS = {"overpass": [], "nominatim": []}
_n = [0]


def _no_net(*a, **k):
    raise AssertionError("network call attempted in a unit test")


def fresh_db():
    """A new empty DB and clean in-process state for one test."""
    # (review of #100) the intermittent "database is locked" here: a tile or hedged-mirror thread a previous test
    # left running (daemon, often sleeping on a slow fake mirror), or search's background request-log writer, calls
    # store.connect() after store.DB is repointed below, and runs the schema script on the NEW file while this thread
    # sets `PRAGMA journal_mode=WAL` on it. Let them finish before switching stores (as test_lineage._quiesce does).
    if "dealfinder.atlas.search" in sys.modules:
        sys.modules["dealfinder.atlas.search"].flush_writes(10.0)
    for th in threading.enumerate():
        if th is not threading.current_thread() and th.name.startswith(("atlas-tiles", "overpass-")):
            th.join(10.0)
    _n[0] += 1
    store.DB = TMP / f"atlas{_n[0]}.db"
    V._inflight.clear(); V._health.clear(); V._slots.clear(); V._label_retry.clear(); V._label_locks.clear()
    V.STATS.clear()
    CALLS["overpass"].clear(); CALLS["nominatim"].clear()
    V._overpass_request = _no_net
    V._nominatim = _no_net
    V.EXTRACT = "0"
    V.OVERPASS = True     # (2026-11-27) off by default (ATLAS_OVERPASS); these tests drive the mirror client (mocked)
    V.HEDGE_S, V.RETRY_GAP_S, V.FAIL_BACKOFF_S, V.FAST_RETRY_GAP_S = 5.0, 0.01, 60, 0.01
    return store.connect()


def el(i, name, lat, lon, **tags):
    t = {"name": name, "amenity": "restaurant"}
    t.update({k.replace("__", ":"): v for k, v in tags.items()})
    return {"type": "node", "id": i, "lat": lat, "lon": lon, "tags": t}


def serve(elements, delay=0.0, fail_hosts=()):
    def fake(mirror, query, timeout):
        CALLS["overpass"].append((mirror, query))
        if delay:
            time.sleep(delay)
        if any(h in mirror for h in fail_hosts):
            raise RuntimeError("HTTP 504")
        return elements
    V._overpass_request = fake


# a made-up town centred in the middle of one tile, so a 1 km circle touches exactly one tile
LAT, LON = 41.535, -93.615
TOWN = [
    el(1, "Subway", LAT + 0.001, LON, amenity="fast_food", brand="Subway", cuisine="sandwich",
       addr__housenumber="12", addr__street="Elm Street", addr__city="Testville"),
    el(2, "Taco Bell Cantina", LAT + 0.002, LON, amenity="fast_food"),
    el(3, "Starbucks", LAT - 0.0012, LON, amenity="cafe", brand="Starbucks Coffee", brand__website="https://www.starbucks.com"),
    el(4, "The Rusty Anchor", LAT, LON + 0.002, amenity="bar", website="https://rustyanchor.example",
       opening_hours="Mo-Su 16:00-02:00", cuisine="burger", diet__vegan="yes",
       addr__housenumber="400", addr__street="Dock Road"),
    el(5, "Lucky's Taproom", LAT, LON - 0.003, amenity="pub"),
    {"type": "way", "id": 6, "center": {"lat": LAT + 0.004, "lon": LON + 0.001},
     "tags": {"name": "Hop Yard Brewing", "craft": "brewery"}},
    {"type": "node", "id": 7, "lat": LAT, "lon": LON, "tags": {"amenity": "restaurant"}},        # no name: skipped
]


def test_tile_math():
    t = V.tile_of(LAT, LON)
    s, w, n, e = V.tile_bounds(t)
    assert s <= LAT < n and w <= LON < e and abs((n - s) - V.TILE_DEG) < 1e-9
    assert V.tiles_within(LAT, LON, 1000) == [t], "a small circle in a tile's middle needs one tile"
    corner = V.tiles_within(s + 0.0005, w + 0.0005, 500)
    assert len(corner) == 4 and corner[0] == V.tile_of(s + 0.0005, w + 0.0005), corner
    # the circle test drops the diagonal tile when the point is near one edge only
    edge = V.tiles_within(s + 0.0005, (w + e) / 2, 500)
    assert len(edge) == 2, edge
    big = V.tiles_within(LAT, LON, 8000)
    assert big[0] == t and len(big) == len(set(big)) and 15 <= len(big) <= 50, len(big)
    # every venue-bearing point in the circle is inside some returned tile
    for dlat, dlon in ((0.06, 0), (-0.06, 0), (0, 0.08), (0, -0.08), (0.04, 0.05)):
        if store.haversine_m(LAT, LON, LAT + dlat, LON + dlon) <= 8000:
            assert V.tile_of(LAT + dlat, LON + dlon) in big
    # antimeridian: both sides, longitudes stay in range
    am = V.tiles_within(-17.0, 179.99, 3000)
    lons = [V.tile_bounds(x)[1] for x in am]
    assert any(x > 179 for x in lons) and any(x < -179 for x in lons) and all(-180 <= x < 180 for x in lons), am
    assert V.tile_of(10, 190) == V.tile_of(10, -170)
    assert V.tiles_within(89.9, 10, 2000) and V.tiles_within(-89.9, 10, 2000)      # poles do not blow up
    assert V.tiles_within(64.15, -21.94, 2000)                                     # Reykjavik, high latitude
    q = V.overpass_query([t])
    assert "fast_food" in q and "nightclub" in q and "brewery" in q and f"({s},{w},{n},{e})" in q


def test_ensure_loads_and_caches():
    con = fresh_db()
    serve(TOWN)
    r = V.ensure_venues(LAT, LON, 1000)
    assert r["loaded"] == 6 and r["failed"] == [] and r["tiles"] == 1, r
    assert len(CALLS["overpass"]) == 1
    rows = {v["venue_id"]: v for v in map(dict, con.execute("SELECT * FROM venues"))}
    assert set(rows) == {"node/1", "node/2", "node/3", "node/4", "node/5", "way/6"}, set(rows)
    sub, tb, sb, ra, lt, hop = (rows[k] for k in ("node/1", "node/2", "node/3", "node/4", "node/5", "way/6"))
    assert sub["brand_key"] == "subway" and tb["brand_key"] == "taco bell" and sb["brand_key"] == "starbucks"
    assert ra["brand_key"] is None and lt["brand_key"] is None, "local venues carry no brand"
    assert sub["addr"] == "12 Elm Street, Testville" and ra["addr"] == "400 Dock Road" and lt["addr"] == ""
    assert ra["cuisine"] == "burger;vegan;vegetarian" and ra["website"] == "https://rustyanchor.example"
    assert ra["opening_hours"] == "Mo-Su 16:00-02:00" and sb["website"] == "https://www.starbucks.com"
    assert ra["norm_name"] == "the rusty anchor" and lt["norm_name"] == "lucky taproom"
    assert hop["amenity"] == "brewery" and abs(hop["lat"] - (LAT + 0.004)) < 1e-9
    assert all(v["cell"] == store.cell_of(v["lat"], v["lon"]) and v["source"] == "osm" for v in rows.values())
    t = con.execute("SELECT * FROM venue_tiles").fetchall()
    assert len(t) == 1 and t[0]["status"] == "ok" and t[0]["n"] == 6 and t[0]["error"] is None
    b = {x["brand_key"]: dict(x) for x in con.execute("SELECT * FROM brands")}
    assert set(b) == {"subway", "taco bell", "starbucks"} and b["subway"]["n_venues"] == 1, b
    assert "starbucks.com" in json.loads(b["starbucks"]["domains"]) and b["starbucks"]["deals_url"].startswith("https://")
    assert b["starbucks"]["name"] == "Starbucks"
    # second call: served from the store, no network
    V._overpass_request = _no_net
    r2 = V.ensure_venues(LAT, LON, 1000)
    assert r2["loaded"] == 0 and r2["failed"] == [] and r2["cached"] == 1, r2


def test_local_extract_loads_new_tiles_without_overpass():
    """2026-11-18: in a city never asked about, 92 of 105 first answers said "still searching" while Overpass took
    25-78 s. A tile never loaded and wholly inside the local extract's boundary is read from the extract (same rows
    as Overpass gives); a tile outside it asks Overpass only when the owner turned it on (ATLAS_OVERPASS=1). The
    60-day refresh of a tile inside the extract reads the extract (tests/atlas/test_osm_extract.py)."""
    con = fresh_db()
    path = str(TMP / "extract.sqlite")
    rows = [(e["type"], e["id"], e.get("lat", (e.get("center") or {}).get("lat")),
             e.get("lon", (e.get("center") or {}).get("lon")), e["tags"]) for e in TOWN]
    box = [(LON - 0.2, LAT - 0.2), (LON + 0.2, LAT - 0.2), (LON + 0.2, LAT + 0.2), (LON - 0.2, LAT + 0.2), (LON - 0.2, LAT - 0.2)]
    cut = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat(timespec="seconds")
    V.write_extract(path, rows, [box], source="test.osm.pbf", osm_date=cut.replace("+00:00", "Z"))
    V.EXTRACT = path
    r = V.ensure_venues(LAT, LON, 1000, timeout_s=5)                 # _overpass_request raises if called
    assert r["loaded"] == 6 and r["failed"] == [] and not CALLS["overpass"], r
    # (review of #28) the tile is dated by the extract's data, so its refresh comes when the data is 60 days old
    assert {x[0] for x in con.execute("SELECT fetched_at FROM venue_tiles")} == {cut}
    from_extract = {v["venue_id"]: dict(v) for v in con.execute("SELECT * FROM venues")}
    con2 = fresh_db()
    serve(TOWN)
    V.ensure_venues(LAT, LON, 1000)
    from_overpass = {v["venue_id"]: dict(v) for v in con2.execute("SELECT * FROM venues")}
    drop = lambda d: {k: {c: round(x, 7) if c in ("lat", "lon") else x for c, x in v.items() if c != "fetched_at"}  # noqa: E731
                      for k, v in d.items()}                         # (OSM stores 7 decimals; so does the extract)
    a_, b_ = drop(from_extract), drop(from_overpass)
    assert a_ == b_, [(k, a_.get(k), b_.get(k)) for k in set(a_) | set(b_) if a_.get(k) != b_.get(k)][:2]
    # a tile reaching outside the boundary: Overpass, as before
    con = fresh_db()
    V.EXTRACT = path
    assert V.extract_covers(V.tile_of(LAT, LON)) and not V.extract_covers(V.tile_of(LAT + 0.21, LON))
    serve(TOWN)
    V.ensure_venues(LAT + 0.21, LON, 500)
    assert len(CALLS["overpass"]) == 1
    # the refresh of a loaded tile outside the extract: Overpass (when it is on)
    old = "2020-01-01T00:00:00+00:00"
    con.execute("UPDATE venue_tiles SET fetched_at=?", (old,))
    con.commit()
    V.ensure_venues(LAT + 0.21, LON, 500)
    assert len(CALLS["overpass"]) == 2
    assert V._in_rings(LAT, LON, [box]) and not V._in_rings(LAT + 1, LON, [box])
    # an extract whose data is past TILE_TTL_S is not used: Overpass, as before
    con = fresh_db()
    old = (datetime.now(timezone.utc) - timedelta(seconds=V.TILE_TTL_S + 86400)).isoformat(timespec="seconds")
    V.write_extract(path, rows, [box], source="test.osm.pbf", osm_date=old)
    V.EXTRACT = path
    serve(TOWN)
    V.ensure_venues(LAT, LON, 1000)
    assert len(CALLS["overpass"]) == 1 and V._extract_date(path) is None
    V.EXTRACT = "0"


def test_failover_and_failure_backoff():
    con = fresh_db()
    serve(TOWN, fail_hosts=("overpass-api.de",))
    r = V.ensure_venues(LAT, LON, 1000)
    assert r["failed"] == [] and r["loaded"] == 6, r
    hosts = [m for m, _ in CALLS["overpass"]]
    assert "overpass-api.de" in hosts[0] and len(hosts) == 2, "second mirror asked right after the first failed"
    assert V.STATS["overpass-api.de fail"] == 1
    # a quick gateway error is retried within the fetch and earns no cooldown ...
    assert not V._health.get(V.MIRRORS[0], {}).get("fails")
    # ... a slow failure (a timeout) does: that mirror is then asked last
    V._record(V.MIRRORS[0], False, 30.0)
    assert "overpass-api.de" in V._mirror_order()[-1]

    con = fresh_db()
    serve(TOWN, fail_hosts=("overpass", "mail.ru"))
    r = V.ensure_venues(LAT, LON, 1000)
    tile = V.tile_of(LAT, LON)
    assert r["failed"] == [tile] and r["loaded"] == 0 and "504" in r["errors"][tile], r
    assert len(CALLS["overpass"]) == len(V.MIRRORS) * (V.MAX_ATTEMPTS + V.MAX_FAST_RETRIES), \
        "each mirror tried a bounded number of times"
    row = con.execute("SELECT * FROM venue_tiles WHERE tile=?", (tile,)).fetchone()
    assert row["status"] == "failed" and "HTTP 504" in row["error"]
    # inside the backoff: reported failed, no new request
    V._overpass_request = _no_net
    r = V.ensure_venues(LAT, LON, 1000)
    assert r["failed"] == [tile] and r["loaded"] == 0
    # after the backoff: retried, loads
    V.FAIL_BACKOFF_S = 0
    serve(TOWN)
    r = V.ensure_venues(LAT, LON, 1000)
    assert r["failed"] == [] and r["loaded"] == 6, r
    assert con.execute("SELECT status FROM venue_tiles WHERE tile=?", (tile,)).fetchone()["status"] == "ok"


def test_refresh_after_30_days():
    con = fresh_db()
    serve(TOWN)
    V.ensure_venues(LAT, LON, 1000)
    tile = V.tile_of(LAT, LON)
    with con:
        con.execute("UPDATE venue_tiles SET fetched_at='2020-01-01T00:00:00+00:00' WHERE tile=?", (tile,))
        con.execute("INSERT INTO deals (deal_id, scope, venue_id, title, trust) VALUES ('d1','venue','node/5','x','reported')")
    # refresh fails: old venues keep serving, tile is 'stale', not reported failed, and not retried at once
    serve(TOWN, fail_hosts=("overpass", "mail.ru"))
    r = V.ensure_venues(LAT, LON, 1000)
    assert r["failed"] == [] and r.get("stale") == [tile], r
    assert len(V.nearby(LAT, LON, 1000)) == 6
    V._overpass_request = _no_net
    assert V.ensure_venues(LAT, LON, 1000)["failed"] == []
    # refresh succeeds with two venues gone from the map: the one without deals is dropped, the one with a deal stays
    with con:
        con.execute("UPDATE venue_tiles SET fetched_at='2020-01-01T00:00:00+00:00' WHERE tile=?", (tile,))
    serve([e for e in TOWN if e["id"] not in (4, 5)] + [el(8, "New Noodle Bar", LAT, LON + 0.001)])
    r = V.ensure_venues(LAT, LON, 1000)
    ids = {v["venue_id"] for v in V.nearby(LAT, LON, 2000)}
    # (review of #83) node/4 has a website, so it is held and listed, not deleted (nothing that hangs on a venue is
    # orphaned); node/5 is held for its deal
    assert "node/4" in ids and "node/5" in ids and "node/8" in ids, ids
    assert {h["venue_id"] for h in V.map_gone(con)} == {"node/4", "node/5"}, V.map_gone(con)
    assert con.execute("SELECT status FROM venue_tiles WHERE tile=?", (tile,)).fetchone()["status"] == "ok"
    # a truncated answer (under half the old count) never deletes
    with con:
        con.execute("UPDATE venue_tiles SET fetched_at='2020-01-01T00:00:00+00:00' WHERE tile=?", (tile,))
    serve([TOWN[0]])
    V.ensure_venues(LAT, LON, 1000)
    assert len(V.nearby(LAT, LON, 2000)) >= 5


def test_refresh_keeps_a_website_found_by_name():
    """Discovery writes a venue's own site to venues.website when the map has none; the 60-day refresh (INSERT OR
    REPLACE of the map's row) blanked it again. A website the map itself gives still wins."""
    con = fresh_db()
    serve([el(1, "No Site Saloon", LAT, LON), el(2, "Mapped Site Cafe", LAT, LON + 0.001, website="https://mapped.example"),
           el(3, "Later Tagged Bar", LAT, LON + 0.002)])
    V.ensure_venues(LAT, LON, 1000)
    site = lambda i: con.execute("SELECT website FROM venues WHERE venue_id=?", (f"node/{i}",)).fetchone()["website"]  # noqa: E731
    assert site(1) is None and site(2) == "https://mapped.example"
    tile = V.tile_of(LAT, LON)
    with con:       # what discover.find_sites does
        for i, url in ((1, "https://nositesaloon.example"), (3, "https://found.example")):
            con.execute("UPDATE venues SET website=? WHERE venue_id=? AND (website IS NULL OR website='')", (url, f"node/{i}"))
        con.execute("UPDATE venue_tiles SET fetched_at='2020-01-01T00:00:00+00:00' WHERE tile=?", (tile,))
    serve([el(1, "No Site Saloon (renamed)", LAT, LON), el(2, "Mapped Site Cafe", LAT, LON + 0.001, website="https://moved.example"),
           el(3, "Later Tagged Bar", LAT, LON + 0.002, website="https://osm-says.example")])
    V.ensure_venues(LAT, LON, 1000)
    assert con.execute("SELECT name FROM venues WHERE venue_id='node/1'").fetchone()["name"] == "No Site Saloon (renamed)"
    assert site(1) == "https://nositesaloon.example", "the found website survives the refresh"
    assert site(2) == "https://moved.example" and site(3) == "https://osm-says.example", "the map's own website wins"


def test_open_ocean_is_empty_without_network():
    con = fresh_db()                       # _overpass_request raises if called
    t0 = time.time()
    r = V.ensure_venues(30.0, -40.0, 3000)
    assert r["loaded"] == 0 and r["failed"] == [] and time.time() - t0 < 2, r
    rows = con.execute("SELECT * FROM venue_tiles").fetchall()
    assert rows and all(x["status"] == "ok" and x["n"] == 0 for x in rows)
    assert V.nearby(30.0, -40.0, 3000) == []
    assert not V._open_ocean(V.tile_of(32.7473, -117.2500)), "a coastal tile is fetched, not assumed empty"
    assert not V._open_ocean(V.tile_of(21.3, -157.85)), "islands are land"


def test_concurrent_ensure_fetches_once():
    con = fresh_db()
    serve(TOWN, delay=0.4)
    out, errs = [], []

    def go():
        try:
            out.append(V.ensure_venues(LAT, LON, 1000, timeout_s=10))
        except Exception as e:  # noqa: BLE001
            errs.append(e)
    ths = [threading.Thread(target=go) for _ in range(16)]
    [t.start() for t in ths]
    [t.join() for t in ths]
    assert not errs, errs
    assert len(CALLS["overpass"]) == 1, f"one fetch for 16 concurrent callers, got {len(CALLS['overpass'])}"
    assert all(r["failed"] == [] and r["loaded"] == 6 for r in out), out
    assert con.execute("SELECT COUNT(*) FROM venues").fetchone()[0] == 6
    assert not V._inflight

    # different areas at the same time while another thread reads: no lock errors, everything lands
    con = fresh_db()
    def fake(mirror, query, timeout):
        CALLS["overpass"].append(mirror)
        time.sleep(0.05)
        import re
        s, w = map(float, re.search(r"\(([-\d.]+),([-\d.]+),", query).groups())
        return [el(int(round(s * 100)) * 100000 + int(round(w * 100)) * 100 + k, f"Place {k}", s + 0.01, w + 0.01 + k * 1e-4)
                for k in range(40)]
    V._overpass_request = fake
    # (2026-11-27) points in the US (Kansas to Missouri): a map load stores no venue outside the 50 states and DC
    pts = [(37.005 + 0.3 * k, -99.975 + 0.3 * k) for k in range(12)]    # (tile centres: one tile each)
    stop = threading.Event()

    def reader():
        while not stop.is_set():
            try:
                V.nearby(37.005, -99.975, 5000)
            except Exception as e:  # noqa: BLE001
                errs.append(e)
    rd = threading.Thread(target=reader)
    rd.start()
    ths = [threading.Thread(target=lambda p=p: out.append(V.ensure_venues(p[0], p[1], 500))) for p in pts]
    [t.start() for t in ths]
    [t.join() for t in ths]
    stop.set(); rd.join()
    assert not errs, errs
    assert con.execute("SELECT COUNT(*) FROM venues").fetchone()[0] == 40 * 12
    assert con.execute("SELECT COUNT(*) FROM venue_tiles WHERE status='ok'").fetchone()[0] == 12


def test_timeout_returns_and_late_result_is_stored():
    fresh_db()
    serve(TOWN, delay=0.6)
    t0 = time.time()
    r = V.ensure_venues(LAT, LON, 1000, timeout_s=0.1)
    took = time.time() - t0
    tile = V.tile_of(LAT, LON)
    assert took < 0.4 and r["pending"] == [tile] and r["failed"] == [tile] and r["loaded"] == 0, (took, r)
    assert V.nearby(LAT, LON, 1000) == []
    r2 = V.ensure_venues(LAT, LON, 1000, timeout_s=5)      # joins the fetch already running: no second request
    assert r2["failed"] == [] and len(CALLS["overpass"]) == 1, r2
    assert len(V.nearby(LAT, LON, 1000)) == 6


def test_overpass_request_parsing():
    fresh_db()
    import importlib
    from dealfinder.atlas import thirdparty as TP
    V_real = importlib.import_module("dealfinder.atlas.venues")

    # (2026-11-27) the request goes through atlas/thirdparty.py: its TRANSPORT is the only thing replaced
    def answer(body, gz=False):
        def t(method, url, data, headers, timeout, sink=None):
            if url.endswith("/robots.txt"):
                return 404, {}, b""
            seen["ua"], seen["data"], seen["method"] = headers.get("User-Agent"), data, method
            return 200, ({"Content-Encoding": "gzip"} if gz else {}), (gzip.compress(body) if gz else body)
        return t
    real = TP.TRANSPORT
    TP.GAP_S["x.example"] = 0.0
    try:
        seen = {}
        TP.new_run()
        TP.TRANSPORT = answer(json.dumps({"elements": [TOWN[0]]}).encode(), gz=True)
        f = _REAL_OVERPASS
        assert f("https://x.example/api", "q", 5) == [TOWN[0]]
        assert "dealfinder" in seen["ua"] and seen["data"].startswith(b"data=") and seen["method"] == "POST"
        TP.TRANSPORT = answer(json.dumps(
            {"elements": [], "remark": "runtime error: Query timed out in \"query\" at line 1 after 26 seconds."}).encode())
        try:
            f("https://x.example/api", "q", 5)
            raise SystemExit("a remark must be a failure")
        except RuntimeError as e:
            assert "remark" in str(e)
        TP.TRANSPORT = answer(b"<html>rate limited</html>")
        try:
            f("https://x.example/api", "q", 5)
            raise SystemExit("HTML must be a failure")
        except RuntimeError as e:
            assert "not JSON" in str(e)
    finally:
        TP.TRANSPORT = real
        TP.GAP_S.pop("x.example", None)
        TP.new_run()
    assert V_real is V


def test_nearby():
    fresh_db()
    serve(TOWN)
    V.ensure_venues(LAT, LON, 1000)
    V._overpass_request = _no_net
    near = V.nearby(LAT, LON, 300)
    assert [v["venue_id"] for v in near] == ["node/1", "node/3", "node/4", "node/2", "node/5"], [v["venue_id"] for v in near]
    assert near[0]["distance_m"] == round(store.haversine_m(LAT, LON, LAT + 0.001, LON))
    assert all(a["distance_m"] <= b["distance_m"] for a, b in zip(near, near[1:])) and near[-1]["distance_m"] <= 300
    assert len(V.nearby(LAT, LON, 140)) == 2 and V.nearby(LAT + 1, LON, 500) == []
    assert V.nearby(LAT + 0.2, LON, 500) == [], "never fetches: an unloaded area is just empty"
    plan = " ".join(r[3] for r in store.connect().execute(
        "EXPLAIN QUERY PLAN SELECT * FROM venues WHERE lat BETWEEN 1 AND 2 AND lon BETWEEN 3 AND 4"))
    assert "venues_latlon" in plan, plan


def test_tz_of():
    assert V.tz_of(33.4484, -112.0740) == "America/Phoenix"          # the old code said Eastern
    assert V.tz_of(39.7392, -104.9903) == "America/Denver"
    assert V.tz_of(40.7265, -73.9815) == "America/New_York"
    assert V.tz_of(51.5136, -0.1365) == "Europe/London"
    assert V.tz_of(32.7481, -117.1301) == "America/Los_Angeles"
    assert V.tz_of(45.6793, -111.0373) == "America/Denver"
    assert V.tz_of(21.3069, -157.8583) == "Pacific/Honolulu"
    assert V.tz_of(35.6762, 139.6503) == "Asia/Tokyo"
    assert V.tz_of(-33.8688, 151.2093) == "Australia/Sydney"
    assert V.tz_of(30.0, -40.0).startswith("Etc/GMT")
    from zoneinfo import ZoneInfo
    for p in ((30.0, -40.0), (0.0, 0.0), (-60.0, 170.0), (33.4484, -112.0740)):
        ZoneInfo(V.tz_of(*p))                                          # always a zone Python can load
    # library missing: nautical zone from longitude, POSIX sign (GMT+8 is UTC-8)
    real = V._tz_raw
    try:
        V._tz_raw = _no_net
        assert V.tz_of(32.7, -117.1) == "Etc/GMT+8" and V.tz_of(51.5, 0.1) == "Etc/GMT" and V.tz_of(35, 139) == "Etc/GMT-9"
    finally:
        V._tz_raw = real


def test_race_and_fast_retry():
    """Item 3 (2026-11-09): the wait is each server's queue, so every mirror is asked at once and the first good
    answer wins; a gateway that turns us away in under FAST_FAIL_S is asked again promptly. The hanging mirrors wait
    until the fetch has returned, so its returning is the proof, on a busy machine too (no wall-clock limit)."""
    waited_for = []

    def hang(mirror, returned):
        if not returned.wait(60):
            waited_for.append(V._host(mirror))
    fresh_db()
    V.HEDGE_S = 0.0
    returned = threading.Event()

    def slow_main(mirror, query, timeout):
        CALLS["overpass"].append((mirror, query))
        if "overpass-api.de" in mirror:
            hang(mirror, returned)
        elif "private.coffee" in mirror:
            raise RuntimeError("timeout")
        return TOWN
    V._overpass_request = slow_main
    r = V.ensure_venues(LAT, LON, 1000)
    returned.set()
    assert r["failed"] == [] and r["loaded"] == 6 and not waited_for, (r, waited_for)
    assert {V._host(m) for m, _ in CALLS["overpass"]} == {V._host(m) for m in V.MIRRORS}, "all asked at once"

    # one mirror answers 504 three times and then works; the others hang: the fetch still lands
    fresh_db()
    V.HEDGE_S = 0.0
    returned2 = threading.Event()
    n = {"vk": 0}

    def flaky(mirror, query, timeout):
        CALLS["overpass"].append((mirror, query))
        if "mail.ru" in mirror:
            n["vk"] += 1
            if n["vk"] <= 3:
                raise RuntimeError("HTTP 504")
            return TOWN
        hang(mirror, returned2)
        raise RuntimeError("timeout")
    V._overpass_request = flaky
    r = V.ensure_venues(LAT, LON, 1000)
    returned2.set()
    assert r["failed"] == [] and r["loaded"] == 6 and not waited_for, (r, waited_for)
    assert n["vk"] == 4 and V.STATS["maps.mail.ru fail"] == 3 and V.STATS["maps.mail.ru ok"] == 1
    assert not V._health[V.MIRRORS[2]]["fails"], "quick gateway errors earn no cooldown"


def test_place_nodes_ride_along():
    """Named place nodes come back in the tile query: they are not venues; they name neighbourhoods offline."""
    con = fresh_db()
    q = V.overpass_query([V.tile_of(LAT, LON)])
    assert 'node["place"~"^(suburb|neighbourhood|quarter)$"]["name"]' in q and "out center tags qt" in q
    place = lambda i, name, kind, dlat, dlon: {"type": "node", "id": i, "lat": LAT + dlat, "lon": LON + dlon,  # noqa: E731
                                               "tags": {"name": name, "place": kind}}
    serve(TOWN + [place(900, "Old Town", "suburb", 0.004, 0), place(901, "Mill Quarter", "quarter", 0.001, 0),
                  place(902, "Riverside", "neighbourhood", -0.009, 0.004),
                  {"type": "node", "id": 903, "lat": LAT, "lon": LON, "tags": {"name": "Somewhere", "tourism": "hotel"}}])
    r = V.ensure_venues(LAT, LON, 1000)
    assert r["loaded"] == 6 and con.execute("SELECT COUNT(*) FROM venues").fetchone()[0] == 6, "places are not venues"
    near = V.places_near(LAT, LON, 2500)
    assert [p["name"] for p in near] == ["Mill Quarter", "Old Town", "Riverside"], near
    assert near[1]["kind"] == "suburb" and 400 < near[1]["distance_m"] < 500
    # offline label when the geocoder is down: nearest suburb/neighbourhood (not the micro quarter) + the venues' city
    nominatim(lambda p, q: TimeoutError("timed out"))
    assert V.area_label(LAT, LON) == "Old Town, Testville"
    # the committed gazetteer covers the six October metros with no tile loaded
    assert any(p["name"] == "North Park" for p in V.places_near(32.7481, -117.1301, 2500))


SD_ADDR = {"neighbourhood": "North Park", "city": "San Diego", "county": "San Diego County", "state": "California",
           "ISO3166-2-lvl4": "US-CA", "country": "United States", "country_code": "us"}


def nominatim(answers):
    """answers: callable(path, params) -> response, or an exception instance to raise."""
    def fake(path, params, max_wait_s=1.0):
        CALLS["nominatim"].append((path, dict(params)))
        r = answers(path, params)
        if isinstance(r, Exception):
            raise r
        return r
    V._nominatim = fake


def test_area_label():
    """(review of #80) area_label is offline: Nominatim's usage policy lists "reverse queries in a grid" as
    unacceptable, so no reverse lookup is ever made; the cached label of the square, else the neighbours' agreement,
    else the map's place nodes and the venues' city."""
    con = fresh_db()
    nominatim(lambda p, q: {"address": SD_ADDR})
    key = V._label_key(32.7481, -117.1301)
    with con:
        con.execute("INSERT INTO meta VALUES (?,?)", (key, "North Park, San Diego, CA"))
    assert V.area_label(32.7481, -117.1301) == "North Park, San Diego, CA", "a label cached before 2026-11-27 is kept"
    assert V.area_label(32.7482, -117.1302) == "North Park, San Diego, CA"
    assert V.area_label(32.7570, -117.1301) != "North Park, San Diego, CA", "another square is not the cached one"
    assert V.area_label(32.7570, -117.1301, network=True, budget_s=6) == V.area_label(32.7570, -117.1301)
    assert CALLS["nominatim"] == [], "no reverse lookup, whatever the caller passes"
    # a label cached under the old per-cell key (some were wrong: "Mission Valley" for North Park) is ignored
    con = fresh_db()
    with con:
        con.execute("INSERT INTO meta VALUES (?,?)", ("label:" + store.cell_of(32.7481, -117.1301), "Mission Valley, San Diego, CA"))
    assert V.area_label(32.7481, -117.1301) == "North Park", "the gazetteer's North Park, not the old cell label"
    assert CALLS["nominatim"] == []
    L = V._label_from_address
    assert L({"quarter": "Soho", "city": "London", "state": "England", "ISO3166-2-lvl4": "GB-ENG",
              "country": "United Kingdom", "country_code": "gb"}) == "Soho, London, UK"
    assert L({"suburb": "Manhattan", "city": "City of New York", "ISO3166-2-lvl4": "US-NY", "country_code": "us"}) \
        == "Manhattan, New York, NY"
    assert L({"suburb": "Soho", "city": "City of Westminster", "ISO3166-2-lvl8": "GB-WSM", "ISO3166-2-lvl4": "GB-ENG",
              "country": "United Kingdom", "country_code": "gb"}) == "Soho, London, UK", "was 'Soho, Westminster, UK'"
    assert L({"city_district": "Manhattan Community Board 3", "suburb": "Manhattan", "city": "New York",
              "ISO3166-2-lvl4": "US-NY", "country_code": "us"}) == "Manhattan, New York, NY"
    assert L({"suburb": "Downtown San Diego", "city": "San Diego", "ISO3166-2-lvl4": "US-CA", "country_code": "us"}) \
        == "Downtown San Diego, CA"
    assert L({"neighbourhood": "Shibuya 2", "city": "Shibuya", "country": "Japan", "country_code": "jp"}) \
        == "Shibuya 2, Shibuya, Japan"
    assert L({"town": "Bozeman", "ISO3166-2-lvl4": "US-MT", "country_code": "us"}) == "Bozeman, MT"
    assert L({"suburb": "Le Marais", "city": "Paris", "country": "France", "country_code": "fr"}) == "Le Marais, Paris, France"
    assert L({"city": "Monaco", "country": "Monaco", "country_code": "mc"}) == "Monaco"
    assert L({"country": "United States", "country_code": "us"}) is None
    # nothing cached and no place known: graceful fallback, never cached
    con = fresh_db()
    nominatim(lambda p, q: TimeoutError("timed out"))
    assert V.area_label(45.1234, 0.5678) == "near 45.123,0.568"
    assert V.area_label(32.7481, -117.1301) == "North Park", "the nearest known place"
    assert con.execute("SELECT COUNT(*) FROM meta WHERE k LIKE 'lbl:%'").fetchone()[0] == 0
    assert CALLS["nominatim"] == []
    # fallback uses the city the venues around are tagged with
    serve(TOWN)
    V.ensure_venues(LAT, LON, 1000)
    assert V.area_label(LAT, LON) == "near Testville"
    # the Nominatim labels on disk around a point (the ingest's branch check): own label, then the 8 around it
    con = fresh_db()
    i, j = math.floor(32.7481 / V.LABEL_GRID_DEG), math.floor(-117.1301 / V.LABEL_GRID_DEG)
    with con:
        con.execute("INSERT INTO meta VALUES (?,?)", (f"lbl:{i}_{j}", "North Park, San Diego, CA"))
        con.execute("INSERT INTO meta VALUES (?,?)", (f"lbl:{i + 1}_{j}", "University Heights, San Diego, CA"))
        con.execute("INSERT INTO meta VALUES (?,?)", (f"lbl:{i + 2}_{j}", "Far Away, San Diego, CA"))
    names = V.cached_area_names(32.7481, -117.1301)
    assert names == ["North Park, San Diego, CA", "University Heights, San Diego, CA"], names
    assert CALLS["nominatim"] == []


def test_geocode_place():
    fresh_db()                                                         # any Nominatim call raises
    for vague in ("near me", "me", "here", "Near Me!", " nearby ", "my location", "current location", "around me",
                  "close to me", "home", "", "  ", "??", "m", "around here", "my area", "by me", "us"):
        assert V.geocode_place(vague) is None, vague
    def ans(path, q):
        if q.get("postalcode") == "10001":
            return [{"lat": "40.7484", "lon": "-73.9940", "display_name": "10001, New York, USA", "address": {
                "city": "City of New York", "postcode": "10001", "ISO3166-2-lvl4": "US-NY", "country_code": "us"}}]
        if "north park" in (q.get("q") or "").lower():
            return [{"lat": "32.7409", "lon": "-117.1297", "importance": 0.55, "display_name": "North Park, San Diego, California",
                     "address": SD_ADDR}]
        return []
    nominatim(ans)
    assert tuple(V.geocode_place("North Park San Diego")) == (32.7409, -117.1297, "North Park, San Diego, CA")
    assert tuple(V.geocode_place("near North Park San Diego")) == (32.7409, -117.1297, "North Park, San Diego, CA")
    assert tuple(V.geocode_place("north park san diego")) == (32.7409, -117.1297, "North Park, San Diego, CA")
    assert len(CALLS["nominatim"]) == 1, "cached per normalised text"
    assert CALLS["nominatim"][-1][1].get("countrycodes") == "us"
    # (2026-11-29) a ZIP is the Census ZCTA point (atlas/zcta.py), offline: Nominatim is not asked
    assert tuple(V.geocode_place("10001", load_s=0)) == (40.75065, -73.9973, "New York, NY 10001")
    assert len(CALLS["nominatim"]) == 1, "a ZIP never reaches Nominatim"
    n = len(CALLS["nominatim"])
    assert V.geocode_place("zzqx nowhere land") is None and V.geocode_place("zzqx nowhere land") is None
    # (review of #82) one search per typed place, US only; a miss is cached for good (never a second request)
    assert len(CALLS["nominatim"]) == n + 1, "a miss is cached too (one plain search, once)"
    assert "layer" not in CALLS["nominatim"][-1][1] and CALLS["nominatim"][-1][1].get("countrycodes") == "us"
    nominatim(lambda p, q: {"address": SD_ADDR})
    n = len(CALLS["nominatim"])
    # (review of #80) typed coordinates are labelled offline: no reverse lookup
    assert tuple(V.geocode_place("32.7481, -117.1301")) == (32.7481, -117.1301, V.area_label(32.7481, -117.1301))
    assert len(CALLS["nominatim"]) == n
    nominatim(lambda p, q: TimeoutError("x"))
    n = len(CALLS["nominatim"])
    try:                                    # round 12: a geocoder that does not answer is said as such, after one retry
        V.geocode_place("Some Other Place")
        raise AssertionError("a timeout is not 'no such place'")
    except V.GeocodeUnavailable:
        pass
    assert len(CALLS["nominatim"]) == n + 2, "one retry"


def test_review82_us_only_and_one_search():
    """(review of #82) A wrong location is worse than none. A name or address is one plain US-only search; a result
    abroad, or a whole state, is no reading; two far-apart readings of "street, city" about as likely are a "which
    one?" question. (2026-11-29) ZIPs no longer reach Nominatim: test_zip_codes_from_the_census_file."""
    fresh_db()

    def ans(path, q):
        t = (q.get("q") or "").lower()
        if t == "100 main st, springfield":
            return [{"lat": "39.80", "lon": "-89.65", "importance": 0.30, "addresstype": "house", "category": "building",
                     "place_rank": 30, "name": "", "address": {"city": "Springfield", "ISO3166-2-lvl4": "US-IL",
                     "country_code": "us", "road": "Main St", "house_number": "100"}},
                    {"lat": "42.10", "lon": "-72.59", "importance": 0.29, "addresstype": "house", "category": "building",
                     "place_rank": 30, "name": "", "address": {"city": "Springfield", "ISO3166-2-lvl4": "US-MA",
                     "country_code": "us", "road": "Main St", "house_number": "100"}}]
        if t == "texas":
            return [{"lat": "31.2", "lon": "-99.5", "importance": 0.9, "addresstype": "state", "category": "boundary",
                     "place_rank": 8, "name": "Texas", "address": {"state": "Texas", "country_code": "us"}}]
        if t == "rue de rivoli 1":
            return [{"lat": "48.86", "lon": "2.34", "importance": 0.3, "addresstype": "house", "category": "building",
                     "place_rank": 30, "address": {"country_code": "fr"}}]
        return []
    nominatim(ans)
    # names and addresses: one plain US-only search; abroad or a whole state is no reading
    assert V.geocode_place("Rue de Rivoli 1") is None and V.geocode_place("Texas") is None
    assert len(CALLS["nominatim"]) == 2 and all(c[1].get("countrycodes") == "us" and "layer" not in c[1]
                                                for c in CALLS["nominatim"]), CALLS["nominatim"]
    sp = V.geocode_place("100 Main St, Springfield")
    assert sp["ambiguous"] is True and len(sp["alternatives"]) == 2, "two Springfields: a question, never a pick"


def _pc(lat, lon, pc, name="", category="building", addresstype="house", importance=0.3, city="Philadelphia",
        st="PA"):
    return {"lat": str(lat), "lon": str(lon), "importance": importance, "addresstype": addresstype,
            "category": category, "place_rank": 30, "name": name,
            "address": {"city": city, "postcode": pc, "ISO3166-2-lvl4": f"US-{st}", "country_code": "us"}}


def test_zip_codes_from_the_census_file():
    """(2026-11-29) A typed ZIP is placed at its Census ZCTA internal point (data/seed/zcta_points.json, atlas/zcta.py),
    offline, and never sent to Nominatim (its ZIP points came back 4.2 km off for 19103 and 31 km off for 59001 in the
    two live tests). "ZIP + words" too; a ZIP the file lacks (PO-box-only, new, a territory) is not found; words naming
    another state are not found. A typed ADDRESS that ends in a ZIP keeps its one Nominatim search, and a reading
    far outside that ZIP's area is dropped."""
    from dealfinder.atlas import zcta
    con = fresh_db()                                                   # any Nominatim call raises (_no_net)
    assert zcta.source() == "seed" and len(zcta.table()) > 33_000
    for typed, want in (("19103", (39.95337, -75.17419)), ("Philadelphia, PA 19103", (39.95337, -75.17419)),
                        ("19103 Philadelphia", (39.95337, -75.17419)), ("zip 19103", (39.95337, -75.17419)),
                        ("19103-6998", (39.95337, -75.17419)), ("59001", (45.53016, -109.53999)),
                        ("Washington, DC 20001", (38.91035, -77.01774))):
        g = V.geocode_place(typed, load_s=0)
        assert g and (g["lat"], g["lon"]) == want and g["kind"] == "postcode" and not g["ambiguous"], (typed, g)
    assert V.geocode_place("19103", load_s=0)["label"] == "Philadelphia, PA 19103"
    assert V.geocode_place("59001", load_s=0)["label"] == "ZIP 59001", "no bundled city there: the ZIP alone"
    for typed in ("20500", "00601", "96910", "99999", "Chicago, IL 19103", "19103, California"):
        assert V.geocode_place(typed, load_s=0) is None, typed       # not in the file, a territory, or words disagree
    assert CALLS["nominatim"] == [] and con.execute("SELECT COUNT(*) FROM meta WHERE k LIKE 'geo4%'").fetchone()[0] == 0
    # a ZIP that reaches the search function anyway sends nothing
    assert V._search_places("19103") == [] and V._search_places("Philadelphia, PA 19103") == []
    assert CALLS["nominatim"] == []
    # a ZIP's point is the Census point itself, never snapped to a venue cluster (even with dense venues around it)
    with con:
        for i in range(20):
            la, lo = 39.9580 + i * 0.0001, -75.1650
            con.execute("INSERT INTO venues (venue_id, name, norm_name, amenity, lat, lon, cell, source, fetched_at) "
                        "VALUES (?,?,?,?,?,?,?,?,?)", (f"node/zz{i}", f"Bar {i}", f"bar {i}", "bar", la, lo,
                                                       store.cell_of(la, lo), "osm", store.now_iso()))
    g = V.geocode_place("19103", load_s=0)
    assert (g["lat"], g["lon"]) == (39.95337, -75.17419) and g["snapped"] is False, g
    # public.resolve_place: the ZIP answers on a server that does not geocode free text too; a miss says why
    from dealfinder import public
    os.environ["DEALFINDER_PUBLIC"] = "1"
    try:
        la, lo, label = public.resolve_place("19103")
        assert (round(la, 3), round(lo, 3)) == (39.953, -75.174) and "19103" in label
        try:
            public.resolve_place("20500")
            raise AssertionError("20500 has no ZCTA: not found")
        except public.BadInput as e:
            assert "could not find ZIP 20500" in str(e) and e.extra.get("error") == "zip_not_found", e
        # (2026-12-16) a business name is not looked up; the refusal says a ZIP and a city answer too, not only areas
        try:
            public.resolve_place("Crust and Brew")
            raise AssertionError("a business name is not geocoded on the public server")
        except public.BadInput as e:
            assert "a spot or street address needs its city and state" in str(e), e
            assert "a US ZIP code" in str(e) and "a US city" in str(e), e
    finally:
        os.environ.pop("DEALFINDER_PUBLIC", None)
    assert CALLS["nominatim"] == []
    # a typed address ending in its ZIP: one search; a reading 30 km away from 10028 is dropped, the right one kept
    met = _pc(40.7794, -73.9632, "10028", name="Metropolitan Museum of Art", category="tourism",
              addresstype="tourism", importance=0.6, city="New York", st="NY")
    far = _pc(41.05, -73.80, "10028", city="Elsewhere", st="NY")
    nominatim(lambda p, q: [far, met])
    g = V.geocode_place("1000 5th Ave, New York, NY 10028", load_s=0)
    assert store.haversine_m(g["lat"], g["lon"], 40.7794, -73.9632) < 50 and g["alternatives"] == [], g
    assert len(CALLS["nominatim"]) == 1 and CALLS["nominatim"][0][1]["q"] == "1000 5th Ave, New York, NY 10028"
    nominatim(lambda p, q: [far])
    assert V.geocode_place("1 Nowhere Rd, New York, NY 10028", load_s=0) is None, "only a far reading: not found"
    # a leading 5-digit house number is not a ZIP ("10001 Westheimer" is in Houston); and a postcode result from
    # Nominatim is never a reading, whatever text brought it
    pc59 = {"lat": "45.6735236", "lon": "-109.7774555", "importance": 0.12, "addresstype": "postcode", "type": "postcode",
            "category": "place", "place_rank": 21, "name": "59001",
            "address": {"postcode": "59001", "ISO3166-2-lvl4": "US-MT", "country_code": "us"}}
    nominatim(lambda p, q: [pc59])
    assert V.geocode_place("59001 Absarokee", load_s=0) is None, "Nominatim's 59001 point (31 km off) is not used"
    assert zcta.zip_ask("10001 Westheimer") is None and zcta.zip_ask("10001 Westheimer Rd") is None
    assert zcta.zip_ask("19103 Philadelphia") == "19103" and zcta.zip_ask("59001 Montana") == "59001"
    assert zcta.zip_ask("Miami, FL 33130") == "33130" and zcta.zip_ask("Hartford, CT 06103") == "06103"
    # pure helpers
    assert zcta.zip_ask("1000 5th Ave, New York, NY 10028") is None and zcta.zip_ask("Pier 39") is None
    assert zcta.zip_ask("10003 10011") is None and zcta.zip_ask("5th ave 10003") is None
    assert zcta.words_state("Washington, DC 20001") == "DC" and zcta.words_state("Washington 20001") is None
    assert zcta.words_state("ZIP code 59001, Montana") == "MT" and zcta.words_state("19103") is None


def test_zcta_file_parse_build_and_a_hand_dropped_file():
    """(2026-11-29) The gazetteer text parses (the trailing-blank header of the 2024 file included), the territories'
    ranges and points abroad are dropped, and with no seed the raw file the owner drops in data/cache/census/ is read.
    The download goes through atlas/thirdparty.py and is refused inside a store-only job."""
    from dealfinder.atlas import zcta, netguard
    txt = ("GEOID\tALAND\tAWATER\tALAND_SQMI\tAWATER_SQMI\tINTPTLAT\tINTPTLONG                    \n"
           "00601\t166836392\t798613\t64.416\t0.308\t18.180555\t-66.749961     \n"
           "19103\t1523000\t20000\t0.588\t0.008\t39.953371\t-75.174194   \n"
           "59001\t371000000\t1000000\t143.2\t0.4\t45.530160\t-109.539990\n"
           "12345\t1000000\t0\t0.4\t0\t48.86\t2.34\n"
           "bad\tline\n")
    p = zcta.parse(txt)
    assert set(p) == {"19103", "59001", "12345"} and p["19103"] == (39.95337, -75.17419, 0.7), p
    assert set(zcta.build(txt)) == {"19103", "59001"}, "Paris is not in the 50 states"
    try:
        zcta.parse("A\tB\n1\t2\n")
        raise AssertionError("not a ZCTA file")
    except ValueError:
        pass
    saved = (zcta.SEED, zcta.CACHE_DIR)
    d = TMP / "zcta_drop"
    (d / "census").mkdir(parents=True, exist_ok=True)
    try:
        zcta.SEED, zcta.CACHE_DIR = d / "missing.json", d / "census"
        zcta.table.cache_clear()
        assert zcta.table() == {} and zcta.source() == "none" and zcta.lookup("19103") is None
        import zipfile as _zf
        with _zf.ZipFile(d / "census" / "2024_Gaz_zcta_national.zip", "w") as z:
            z.writestr("2024_Gaz_zcta_national.txt", txt)
        zcta.table.cache_clear()
        assert zcta.source() == "raw" and zcta.lookup("19103") == (39.95337, -75.17419, 0.7)
        assert zcta.zcta_file(fetch=False).name == "2024_Gaz_zcta_national.zip"
        out = d / "seed.json"
        zcta.write_seed(zcta.table(), out, "2026-11-29")
        doc = json.loads(out.read_text())
        assert doc["source"] == zcta.URL and doc["zcta"]["59001"] == [45.53016, -109.53999, 10.9]
        (d / "census" / "2024_Gaz_zcta_national.zip").unlink()
        zcta.table.cache_clear()
        try:
            zcta.zcta_file(fetch=False)
            raise AssertionError("nothing to read and no fetch")
        except FileNotFoundError:
            pass
        with netguard.store_only("test"):
            try:
                zcta.zcta_file(fetch=True)
                raise AssertionError("a store-only job cannot download")
            except (netguard.NetworkForbidden, RuntimeError):
                pass
    finally:
        zcta.SEED, zcta.CACHE_DIR = saved
        zcta.table.cache_clear()
    assert zcta.lookup("19103") == (39.95337, -75.17419, 0.7)


def test_review86_no_zip_reaches_nominatim_and_the_zip_area_is_searched():
    """(review of #86) No ZIP reaches Nominatim by any typed form: alone, with deal words, with a city, "ZIP 92104",
    ZIP+4, in q. A full street address keeps its one search, the ZIP only a check. A 5-digit house number with no
    street word ("10001 Westheimer") is neither a ZIP nor sent: a question. Territories and military ZIPs are out of
    scope. A ZIP ask searches the ZIP's own extent and says so."""
    from dealfinder import public
    from dealfinder.atlas import zcta
    fresh_db()
    nominatim(lambda p, q: AssertionError("a ZIP reached Nominatim: " + str(q)))
    for typed in ("92104", "92104 happy hour", "San Diego 92104", "ZIP 92104", "zip code 92104", "92104-1234",
                  "San Diego, CA 92104-1234", "near 92104", "92104 tacos", "#92104"):
        g = V.geocode_place(typed, load_s=0)
        assert g and (g["lat"], g["lon"]) == (32.74193, -117.12781) and g["kind"] == "postcode", (typed, g)
        la, lo, label = public.resolve_place(typed)
        assert (la, lo) == (32.74193, -117.12781) and "92104" in label, (typed, label)
    for typed in ("10001 Westheimer", "11211 Brooklyn", "123 Main 92104", "10003 10011", "59001 Absarokee"):
        assert V.geocode_place(typed, load_s=0) is None, typed
        try:
            public.resolve_place(typed)
            raise AssertionError(typed)
        except public.BadInput as e:
            assert e.extra.get("error") == "zip_or_address", (typed, e)
    for typed, where in (("00901", "territory"), ("96910", "territory"), ("09012", "military"), ("96201", "military")):
        try:
            public.resolve_place(typed)
            raise AssertionError(typed)
        except public.BadInput as e:
            assert e.extra.get("error") == "out_of_scope" and where in str(e) and "50 US states" in str(e), e
    for typed in ("99999", "Chicago 19103", "Chicago, IL 19103"):
        try:
            public.resolve_place(typed)
            raise AssertionError(typed)
        except public.BadInput as e:
            assert e.extra.get("error") == "zip_not_found", (typed, e)
    assert CALLS["nominatim"] == [], CALLS["nominatim"]
    # a full street address: one search, the house number is not the ZIP, the ZIP and the state are checks
    assert zcta.address_zip("10001 Westheimer Rd") is None and zcta.address_zip("10001 Westheimer Rd, TX 77042") == "77042"
    right = _pc(29.7372, -95.5196, "77042", city="Houston", st="TX")
    nominatim(lambda p, q: [right])
    g = V.geocode_place("10001 Westheimer Rd, Houston, TX 77042", load_s=0)
    assert g and store.haversine_m(g["lat"], g["lon"], 29.7372, -95.5196) < 50, g
    assert CALLS["nominatim"][-1][1]["q"] == "10001 Westheimer Rd, Houston, TX 77042"
    wrong_state = _pc(29.7372, -95.5196, "77042", city="Houston", st="TX")
    nominatim(lambda p, q: [wrong_state])
    assert V.geocode_place("10001 Westheimer Rd, Houston, OK", load_s=0) is None, "the text says Oklahoma"
    # 92104's point is 32.742,-117.128 (r 1.7 km): a reading 9 km away (beyond r + 5 km) is dropped
    far = _pc(32.8230, -117.1278, "92104", city="San Diego", st="CA")
    nominatim(lambda p, q: [far])
    assert V.geocode_place("3000 University Ave, San Diego, CA 92104", load_s=0) is None
    near = _pc(32.7485, -117.1300, "92104", city="San Diego", st="CA")
    nominatim(lambda p, q: [near])
    assert V.geocode_place("3001 University Ave, San Diego, CA 92104", load_s=0)
    # a whole county or state is no reading
    county = {"lat": "32.95", "lon": "-116.85", "importance": 0.7, "addresstype": "county", "category": "boundary",
              "place_rank": 12, "name": "San Diego County", "address": {"ISO3166-2-lvl4": "US-CA", "country_code": "us"}}
    nominatim(lambda p, q: [county])
    assert V.geocode_place("San Diego County", load_s=0) is None
    # a ZIP in q, and a large ZIP: the area searched is the ZIP's extent, and the answer says the area is the ZIP
    n0 = len(CALLS["nominatim"])
    nominatim(lambda p, q: AssertionError("a ZIP reached Nominatim: " + str(q)))
    out = public.deals_near(q="happy hour in 92104")
    assert out["location"]["zip"]["zip"] == "92104" and out["location"]["radius_m"] in (1600, 2500), out["location"]
    assert "92104" not in json.dumps(out.get("understood") or {}), "the ZIP is the place, not words of the ask"
    assert "ZIP 92104" in out.get("hint", ""), out.get("hint")
    out = public.deals_near(place="93311")
    assert out["location"]["zip"] == {"zip": "93311", "radius_m": 8000} and out["location"]["radius_m"] == 8000, out
    assert "within 8 km of the middle of its area" in out["hint"], out["hint"]
    out = public.deals_near(place="93311", radius_m=1000)
    assert out["location"]["radius_m"] == 1000, "a radius the caller sets stands"
    assert zcta.search_radius_m("10003") is None and zcta.search_radius_m("75217") == 4900
    assert len(CALLS["nominatim"]) == n0


def test_liberty_bell_streets_and_the_landmark_near_the_caller():
    """(2026-11-29) "Liberty Bell": Nominatim's US top ten (saved 2026-11-27) holds Portland's and Denver's replicas, a
    Colorado hamlet, a Missouri shopping centre and two stretches of a road named Liberty Bell in Northeast
    Philadelphia (16 km from the bell), but not the bell. A road never answers a typed name (it would have won
    outright for a caller in Philadelphia); with a caller there, the bias search around the caller finds the bell
    (its object may carry a longer name, "Liberty Bell Center"); with "Liberty Bell, Philadelphia" the one search
    does; with nothing to say Philadelphia it stays a question, and the road is not offered."""
    fresh_db()

    def r(name, lat, lon, cat, typ, imp, city, st):
        return {"lat": str(lat), "lon": str(lon), "importance": imp, "addresstype": typ, "category": cat, "type": typ,
                "place_rank": 30 if cat != "place" else 20, "name": name,
                "address": {"city": city, "ISO3166-2-lvl4": f"US-{st}", "country_code": "us"}}
    plain = [r("Liberty Bell", 45.5150714, -122.678692, "tourism", "tourism", 0.3422, "Portland", "OR"),
             r("Liberty Bell", 39.7388964, -104.9867279, "tourism", "tourism", 0.227, "Denver", "CO"),
             r("Liberty Bell", 37.9352719, -107.7956181, "place", "hamlet", 0.1334, None, "CO"),
             r("Liberty Bell", 39.2316625, -94.4154256, "landuse", "commercial", 0.0801, "Liberty", "MO"),
             r("Liberty Bell", 40.0881285, -74.9671401, "highway", "road", 0.0534, "Philadelphia", "PA"),
             r("Liberty Bell", 40.0880149, -74.9650634, "highway", "road", 0.0534, "Philadelphia", "PA")]
    bell = r("Liberty Bell Center", 39.9496, -75.1503, "tourism", "museum", 0.21, "Philadelphia", "PA")

    def ans(path, q):
        t = (q.get("q") or "").lower()
        if t == "liberty bell" and q.get("viewbox"):
            w, n, e, s = (float(x) for x in q["viewbox"].split(","))
            return [x for x in plain + [bell] if s <= float(x["lat"]) <= n and w <= float(x["lon"]) <= e]
        if t == "liberty bell":
            return plain
        if t == "liberty bell, philadelphia":
            return [plain[4], bell]
        return []
    nominatim(ans)
    caller = (39.9526, -75.1652)                     # Philadelphia City Hall
    g = V.geocode_place("Liberty Bell", near=caller, load_s=0)
    assert store.haversine_m(g["lat"], g["lon"], 39.9496, -75.1503) < 100 and not g["ambiguous"], g
    g = V.geocode_place("Liberty Bell, Philadelphia", load_s=0)
    assert store.haversine_m(g["lat"], g["lon"], 39.9496, -75.1503) < 100 and not g["ambiguous"], g
    g = V.geocode_place("Liberty Bell", load_s=0)
    labels = [a["label"] for a in g["alternatives"]]
    assert g["ambiguous"] and not any("Philadelphia" in x for x in labels), labels   # no road offered as the bell
    # a street is still a reading when the text names one, or is an address
    nominatim(lambda p, q: [plain[4]])
    g = V.geocode_place("Liberty Bell Rd, Philadelphia", load_s=0)
    assert g and store.haversine_m(g["lat"], g["lon"], 40.0881285, -74.9671401) < 50, g


BAR_LAT, BAR_LON = 41.535, -93.615
BARS = [
    el(101, "The Rusty Anchor", BAR_LAT, BAR_LON + 0.002, amenity="bar", addr__housenumber="400", addr__street="Dock Road"),
    el(102, "Lucky's Taproom", BAR_LAT, BAR_LON - 0.003, amenity="pub"),
    el(103, "Sal & Dee's Bar & Grill", BAR_LAT + 0.002, BAR_LON, amenity="bar"),
    el(104, "H", BAR_LAT + 0.0005, BAR_LON, amenity="bar"),
    el(105, "Starbucks", BAR_LAT + 0.006, BAR_LON, amenity="cafe", brand="Starbucks"),
    el(106, "Starbucks", BAR_LAT - 0.001, BAR_LON, amenity="cafe", brand="Starbucks"),
    el(107, "Blue Door Wine Bar", BAR_LAT - 0.002, BAR_LON + 0.001, amenity="bar"),
    el(108, "Blue Moon Diner", BAR_LAT - 0.002, BAR_LON - 0.001, amenity="restaurant"),
    el(109, "Starbucks", BAR_LAT + 0.004, BAR_LON + 0.004, amenity="cafe", brand="Starbucks",
       addr__housenumber="77", addr__street="Mill Avenue"),
    el(110, "Tavern on Fifth", BAR_LAT - 0.004, BAR_LON, amenity="bar", addr__housenumber="250", addr__street="5th Street"),
]


def test_match_venue():
    con = fresh_db()
    serve(BARS)
    V.ensure_venues(BAR_LAT, BAR_LON, 1000)
    V._overpass_request = _no_net
    M = lambda name, addr=None, r=1500: V.match_venue(name, addr, BAR_LAT, BAR_LON, r)  # noqa: E731
    vid = lambda v: v and v["venue_id"]  # noqa: E731
    assert vid(M("Rusty Anchor")) == "node/101", "leading The"
    assert vid(M("the rusty anchor bar & grill")) == "node/101", "generic tail"
    assert vid(M("Luckys Taproom")) == "node/102" and vid(M("Lucky’s Tap Room")) == "node/102", "apostrophes"
    assert vid(M("Sal and Dee's")) == "node/103" and vid(M("Sal & Dees Bar and Grill")) == "node/103"
    assert vid(M("Rusty Ancor")) == "node/101", "a one-letter typo still matches"
    assert M("Rusty Anchor")["distance_m"] == round(store.haversine_m(BAR_LAT, BAR_LON, BAR_LAT, BAR_LON + 0.002))
    # nearest among same-name matches; the street address picks a specific store when given
    assert vid(M("Starbucks")) == "node/106"
    assert vid(M("Starbucks Coffee", "77 Mill Ave, Testville")) == "node/109"
    assert vid(M("Starbucks Reserve Roastery")) == "node/106", "leading-words containment"
    # must not merge distinct venues
    for name in ("H", "h", "The H", "Hooligans", "Harry's", "HQ", "A", "", "Blue", "Blue Door", "Blue Moon Wine Bar",
                 "Rusty Nail", "Anchor", "The Rusty Bucket", "Lucky Strike", "Sal's Pizza", "Door", "Bar", "Tap"):
        got = M(name)
        assert got is None or (name == "Blue Door" and vid(got) == "node/107"), (name, got and got["name"])
    assert vid(M("Blue Door Wine Bar")) == "node/107" and vid(M("Blue Moon Diner")) == "node/108"
    assert vid(M("The Rusty")) == "node/101", "a one-word leading name matches when only one venue fits"
    assert M("Lucky") is not None and M("Starb") is None, "... and not when several do"
    # bracketed agent names: each reading is tried ("listed as", a hotel and its bar)
    assert vid(M("Dockside Hotel (The Rusty Anchor)")) == "node/101"
    assert vid(M("Anchor Bar (listed as Rusty Anchor)")) == "node/101"
    assert V.name_variants("The Roxy Hotel (Roxy Bar)") == ["The Roxy Hotel", "The Roxy Hotel (Roxy Bar)", "Roxy Bar"]
    # one business mapped twice (a node and a building 15 m apart): the same entry whichever side the search is
    # centred on, and the one that already carries deals once there is one
    with con:
        for vid_, dlon in (("node/201", 0.0), ("way/202", 0.00015)):
            con.execute(V._INSERT, [vid_, "Twin Peaks Tavern", "twin peaks tavern", None, "bar", None, BAR_LAT + 0.004,
                                    BAR_LON + dlon, store.cell_of(BAR_LAT + 0.004, BAR_LON + dlon), None, None, "",
                                    "osm", store.now_iso()])
    a = V.match_venue("Twin Peaks Tavern", None, BAR_LAT + 0.004, BAR_LON - 0.002, 1500)
    b = V.match_venue("Twin Peaks Tavern", None, BAR_LAT + 0.004, BAR_LON + 0.002, 1500)
    assert vid(a) == vid(b) == "node/201", (vid(a), vid(b))
    with con:
        con.execute("INSERT INTO deals (deal_id, scope, venue_id, title, trust) VALUES ('tw','venue','way/202','x','reported')")
    assert vid(V.match_venue("Twin Peaks Tavern", None, BAR_LAT + 0.004, BAR_LON - 0.002, 1500)) == "way/202"
    with con:
        con.execute("DELETE FROM deals WHERE deal_id='tw'")
        con.execute("DELETE FROM venues WHERE venue_id IN ('node/201','way/202')")
    # one pub under two names (the map's "The Harp" and an agent-made "The Harp Irish Pub & Grill" 9 m away, same
    # website): a kitchen-type word is not a different business, and either name lands on one entry
    assert V.name_score("The Harp Irish Pub & Grill", "The Harp") >= V.MATCH_MIN
    assert V.name_score("Blue Moon Irish Pub", "Blue Moon Diner") < V.MATCH_MIN
    with con:
        for vid_, nm, dlon, src in (("node/301", "The Harp", 0.0, "osm"), ("agent/302", "Harp Public House", 0.0001, "agent")):
            con.execute(V._INSERT, [vid_, nm, V._brands.norm_name(nm), None, "pub", None, BAR_LAT - 0.004, BAR_LON + dlon,
                                    store.cell_of(BAR_LAT - 0.004, BAR_LON + dlon), "https://theharp.example/", None, "",
                                    src, store.now_iso()])
    assert vid(M("Harp Public House")) == "node/301" and vid(M("The Harp")) == "node/301", "same site, 9 m apart: one venue"
    with con:
        con.execute("DELETE FROM venues WHERE venue_id IN ('node/301','agent/302')")
    assert M("Rusty Anchor", None, 100) is None, "outside the radius"
    # the address contradicts the only same-name venue and cannot be placed anywhere else: the agent's street number
    # is taken to be off, and the deal goes to the venue on the map rather than being dropped (nothing is made)
    nominatim(lambda p, q: [])
    assert vid(M("Rusty Anchor", "12 Other Street")) == "node/101"
    assert con.execute("SELECT COUNT(*) FROM venues WHERE source='agent'").fetchone()[0] == 0
    # address agreement lets a looser name through
    assert vid(M("Fifth Tavern", "250 5th St")) == "node/110"
    assert M("Fifth Tavern") is None
    # another business at an address the map knows (the geocoder does not): made there, as its own venue
    other = M("Dock Road Oyster House", "250 5th St")
    assert other["venue_id"].startswith("agent/") and other["source"] == "agent"
    with con:
        con.execute("DELETE FROM venues WHERE source='agent'")

    # --- agent venues: created once from a street address geocoded before 2026-11-27 (the cache). (review of #80) No
    # Nominatim lookup for an address is sent any more (bulk geocoding is outside its usage policy) ---
    def geo(addr, lat, lon):
        k = V._addr_key(addr)
        with con:
            con.execute("INSERT OR REPLACE INTO meta VALUES (?,?)",
                        (f"geo:addr:{k[0]} {k[1]}|{store.cell_of(BAR_LAT, BAR_LON)}", json.dumps([lat, lon])))
    V._nominatim = _no_net
    geo("900 Canal Street", BAR_LAT + 0.003, BAR_LON + 0.003)
    a = M("Copper Kettle Cantina", "900 Canal Street, Testville")
    assert a and a["venue_id"].startswith("agent/") and len(a["venue_id"]) == 18 and a["source"] == "agent", a
    assert a["cell"] == store.cell_of(a["lat"], a["lon"]) and a["addr"] == "900 Canal Street, Testville"
    n = len(CALLS["nominatim"])
    V._nominatim = _no_net                                            # repeats need no network at all
    assert vid(M("Copper Kettle Cantina", "900 Canal Street, Testville")) == a["venue_id"]
    assert vid(M("Copper Kettle", "900 Canal St")) == a["venue_id"]
    assert vid(M("The Copper Kettle Cantina")) == a["venue_id"]
    assert vid(V.match_venue("Copper Kettle Cantina", "900 Canal St.", BAR_LAT + 0.05, BAR_LON, 300)) == a["venue_id"], \
        "same name and address from another search centre: the same agent venue, by id"
    assert con.execute("SELECT COUNT(*) FROM venues WHERE source='agent'").fetchone()[0] == 1 and n == len(CALLS["nominatim"])
    # a chain found by an agent gets its brand
    geo("15 Canal Street", BAR_LAT - 0.003, BAR_LON + 0.003)
    tb = M("Taco Bell", "15 Canal Street")
    assert tb["venue_id"].startswith("agent/") and tb["brand_key"] == "taco bell"
    assert con.execute("SELECT n_venues FROM brands WHERE brand_key='taco bell'").fetchone()[0] == 1
    # geocode lands too far away, or only on the street (no house number): nothing is made
    geo("31 Canal Street", BAR_LAT + 0.05, BAR_LON)
    assert M("Far Away Grill", "31 Canal Street") is None
    assert M("Streetonly Grill", "44 Canal Street") is None, "not cached, not placeable from the street: nothing"
    assert M("Timeout Grill", "45 Lonely Road") is None
    # no street number: never geocoded
    V._nominatim = _no_net
    assert M("Nameonly Grill", "Canal Street") is None and M("Nameonly Grill", None) is None
    # short junk names never create venues even with an address
    assert M("H", "900 Canal Street") is None
    # the geocoded address is an OSM venue under a looser spelling: that venue, no duplicate
    geo("8 Canal Street", BAR_LAT - 0.002, BAR_LON - 0.001)
    assert vid(M("Blue Moon Dinner House", "8 Canal Street")) == "node/108"
    assert con.execute("SELECT COUNT(*) FROM venues WHERE source='agent'").fetchone()[0] == 2


def test_name_score_and_addr_key():
    S = V.name_score
    assert S("The Smoking Goat", "Smoking Goat") == 1.0 and S("Joe's Pub", "Joes Pub") >= 0.86
    assert S("Sound + Fury Brewery & Kitchen", "Sound and Fury") == 1.0
    assert S("H", "H") == 0.0 and S("H", "Hamilton's Tavern") == 0.0 and S("Aero", "Arlo") == 0.0
    assert S("The Heist", "The Heist Steakhouse") >= 0.86 and S("Rockford Coffee", "Rockford Coffee Roasters") >= 0.86
    assert S("Lucky Strike", "Lucky's Taproom") < 0.8 and S("Rusty", "The Rusty Anchor") == V.WEAK_PREFIX
    assert S("The Rusty Anchor", "Rusty") < 0.8
    assert S("Bar", "Bar") == 1.0 and S("Taco Bell", "Taco Bella") < 0.99
    assert S("Thai Garden", "Thai Orchid") < 0.86 and S("Pizza Hut", "Pizza Port") < 0.86
    K = V._addr_key
    assert K("3175 India Street, San Diego, CA") == K("3175 India St") == ("3175", "india st")
    assert K("12-14 West 5th Avenue Suite 200") == ("12", "w 5th ave") and K("India Street") is None and K(None) is None
    assert V._same_addr(K("250 5th St"), K("250 5th Street, Testville")) is True
    assert V._same_addr(K("250 5th St"), K("252 5th St")) is False and V._same_addr(K("250 5th St"), None) is None
    assert V._agent_id("Copper Kettle", "900 Canal Street, X") == V._agent_id("copper kettle", "900 Canal St")


def _write_gz(path, rows):
    with gzip.open(path, "wt", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r) + "\n")


def test_import_snapshot_synthetic():
    con = fresh_db()
    # a crawl 2 days ago: a fixed October date passed the 30-day refresh on 2026-11-18 and the seeded tile was then
    # refetched (a network call) inside the test (review of #23)
    import datetime as _dt
    crawled = (_dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(days=2)).replace(microsecond=0).isoformat()
    d = TMP / "snap"
    d.mkdir(exist_ok=True)
    def v(i, name, lat, lon, **k):
        return {"osm_id": f"node/{i}", "name": name, "lat": lat, "lon": lon, "amenity": "bar", "brand": None,
                "brand_key": None, "cuisine": None, "addr": "", "website": None, "opening_hours": None,
                "fetched_at": "2026-10-20T22:00:00+00:00", **k}
    _write_gz(d / "venues.jsonl.gz", [
        v(1, "Inside Bar", 32.72, -117.13),                       # tile 1090_-3905 = [32.70,32.73) x [-117.15,-117.12)
        v(2, "Subway", 32.71, -117.14, brand="Subway", brand_key="subway", amenity="fast_food"),
        v(3, "Edge Bar", 32.74, -117.13),                         # tile 1091_-3905: its fetch failed, not marked
        v(4, "Tacos El Unico", 32.72, -117.14, brand_key="tacos el unico", amenity="fast_food"),
        {"osm_id": "node/5", "name": "", "lat": 1, "lon": 1}])
    _write_gz(d / "venues_live.jsonl.gz", [v(6, "DC Bar", 38.9, -77.03, metro="dc")])
    def log(s, w, when="2026-10-20T22:00:00+00:00", status=200):
        return {"kind": "overpass", "status": status, "crawled_at": when,
                "url": f"overpass:({s}, {w}, {round(s + 0.03, 4)}, {round(w + 0.03, 4)})"}
    _write_gz(d / "crawl_log.jsonl.gz", [
        log(32.7, -117.15, crawled), log(32.73, -117.15, status=504),
        {"kind": "chain-doc", "status": 200, "url": "https://example.com/x", "crawled_at": "2026-10-20T00:00:00+00:00"}])
    r = V.import_snapshot(d)
    assert r["venues_added"] == 5 and r["tiles_marked_loaded"] == 1 and r["old_squares_logged"] == 1, r
    tiles = {x["tile"]: dict(x) for x in con.execute("SELECT * FROM venue_tiles")}
    assert set(tiles) == {"1090_-3905"} == {V.tile_of(32.72, -117.13)}, "only the logged square is marked"
    assert tiles["1090_-3905"]["n"] == 3 and tiles["1090_-3905"]["fetched_at"] == crawled
    rows = {x["venue_id"]: dict(x) for x in con.execute("SELECT * FROM venues")}
    assert rows["node/2"]["brand_key"] == "subway" and rows["node/4"]["brand_key"] is None
    assert rows["node/1"]["cell"] == store.cell_of(32.72, -117.13) and rows["node/1"]["norm_name"] == "inside bar"
    assert rows["node/6"]["name"] == "DC Bar"
    assert con.execute("SELECT n_venues FROM brands WHERE brand_key='subway'").fetchone()[0] == 1
    # the seeded tile is served without a fetch; the unmarked neighbour is fetched lazily
    assert V.ensure_venues(32.715, -117.135, 500)["failed"] == []          # _overpass_request raises if called
    serve([])
    V.ensure_venues(32.745, -117.135, 300)
    assert len(CALLS["overpass"]) == 1
    # idempotent, and it never overwrites a later fetch
    with con:
        con.execute("UPDATE venues SET name='Renamed Later', fetched_at='2026-11-09T00:00:00+00:00' WHERE venue_id='node/1'")
    r2 = V.import_snapshot(d)
    assert r2["venues_added"] == 0 and r2["tiles_marked_loaded"] == 0
    assert con.execute("SELECT name FROM venues WHERE venue_id='node/1'").fetchone()[0] == "Renamed Later"


def _place(name, lat, lon, importance, kind="suburb", cc="us", state="US-NY", city=None, box=None, **addr):
    a = {"country_code": cc, "ISO3166-2-lvl4": state, **addr}
    if city:
        a["city"] = city
    a.setdefault(kind if kind in ("suburb", "neighbourhood", "quarter", "city", "village") else "suburb", name)
    r = {"lat": str(lat), "lon": str(lon), "importance": importance, "addresstype": kind, "name": name,
         "category": "place", "display_name": f"{name}, {city or ''}", "address": a}
    if box:
        r["boundingbox"] = [str(x) for x in box]          # south, north, west, east (Nominatim's order)
    return r


def test_geocode_ambiguity_bias_abbreviations_and_snap():
    """geocode_place returns a Place {"lat","lon","label","alternatives","ambiguous","kind","snapped"}: candidates are
    ranked by importance and, with a bias point, by nearness; far-apart rivals with no bias make it a question;
    abbreviations expand only with a city or a bias; neighbourhood results snap to where the venues are."""
    fresh_db()
    hill = [_place("Capitol Hill", 38.889, -77.000, 0.52, city="Washington", state="US-DC"),
            _place("Capitol Hill", 47.623, -122.317, 0.50, city="Seattle", state="US-WA"),
            _place("Capitol Hill", 39.733, -104.980, 0.45, city="Denver", state="US-CO")]
    spring = [_place("Springfield", 39.80, -89.65, 0.60, kind="city", state="US-IL", city="Springfield"),
              _place("Springfield", 37.21, -93.29, 0.58, kind="city", state="US-MO", city="Springfield"),
              _place("Springfield", 42.10, -72.59, 0.57, kind="city", state="US-MA", city="Springfield")]
    village = [_place("Elm Heights", 43.01, -83.69, 0.30, city="Flint", state="US-MI"),     # (Flint: not a _BIG_CITY)
               _place("Elm Heights", 40.7358, -74.0036, 0.52, city="New York")]
    fidi = {"financial district, new york": [_place("Financial District", 40.7075, -74.0089, 0.5, city="New York")],
            "financial district, san francisco": [_place("Financial District", 37.7946, -122.3999, 0.5, city="San Francisco", state="US-CA")]}

    def ans(path, q):
        t = (q.get("q") or "").lower()
        if t == "capitol hill":
            return hill
        if t == "springfield":
            return spring
        if t == "elm heights":
            return village
        if t in fidi:
            return fidi[t]
        if t == "fidi":
            return [_place("Madimba", -4.4, 15.3, 0.2, kind="village", cc="cd", state="CD-KN")]
        if t == "paris":
            return [_place("Paris", 48.8566, 2.3522, 0.88, kind="city", cc="fr", state="FR-75", city="Paris"),
                    _place("Paris", 33.66, -95.55, 0.50, kind="city", state="US-TX", city="Paris")]
        return []
    nominatim(ans)
    g = V.geocode_place("Capitol Hill")
    assert set(g.keys()) == {"lat", "lon", "label", "alternatives", "ambiguous", "kind", "snapped"}, g.keys()
    assert g["ambiguous"] is True and g["label"].startswith("Capitol Hill, Washington") and len(g["alternatives"]) == 3
    # ambiguous: `alternatives` is every reading, the top pick first (a caller that lists them must not drop DC)
    assert [a["label"].split(", ")[1] for a in g["alternatives"]] == ["Washington", "Seattle", "Denver"]
    assert set(g["alternatives"][0]) == {"lat", "lon", "label", "importance"}
    lat, lon, label = g                                           # still unpacks like the old tuple
    assert (lat, lon) == (g[0], g[1]) == (38.889, -77.0) and label == g[2] and json.loads(json.dumps(g))["lat"] == lat
    n = len(CALLS["nominatim"])
    s = V.geocode_place("Capitol Hill", near=(47.61, -122.33))    # asked from Seattle: Seattle's, and no question
    assert s["label"].startswith("Capitol Hill, Seattle") and s["ambiguous"] is False and len(CALLS["nominatim"]) == n, s
    assert V.geocode_place("Springfield")["ambiguous"] is True and len(V.geocode_place("Springfield")["alternatives"]) >= 2
    w = V.geocode_place("Elm Heights")
    assert w["label"].startswith("Elm Heights, New York") and w["ambiguous"] is False, "importance, not result order"
    p = V.geocode_place("Paris")
    # (review of #82) US only: Paris, France is not a reading; Paris, Texas is the one answer, not a question
    assert p["label"].startswith("Paris") and (p["lat"], p["ambiguous"]) == (33.66, False), p
    assert V.geocode_place("Paris", near=(32.78, -96.8))["lat"] == 33.66, "from Dallas, Paris is Paris, Texas"
    # abbreviations: only with a city or a bias; alone it is a question with every reading, never a namesake abroad
    f = V.geocode_place("FiDi")
    assert f["ambiguous"] is True and "Financial District" in f["label"] and len(f["alternatives"]) == 2, f
    assert [a["label"].split(", ")[1] for a in f["alternatives"]] == ["New York", "San Francisco"] and f["label"] == f["alternatives"][0]["label"]
    assert not any((c[1].get("q") or "").lower() == "fidi" for c in CALLS["nominatim"]), "the raw abbreviation is never searched"
    f2 = V.geocode_place("FiDi NYC")
    assert f2["label"] == "Financial District, New York, NY" and f2["ambiguous"] is False and f2["alternatives"] == []
    f3 = V.geocode_place("fidi", near=(37.77, -122.42))
    assert "San Francisco" in f3["label"] and f3["ambiguous"] is False
    # snap: a neighbourhood's centroid can sit inland of where its bars are (Pacific Beach, 1.3 km off Garnet Ave)
    con = fresh_db()
    nominatim(lambda path, q: [_place("Pacific Beach", 32.800, -117.235, 0.5, city="San Diego", state="US-CA",
                                      box=(32.785, 32.815, -117.262, -117.225))])
    g0 = V.geocode_place("Pacific Beach, San Diego", load_s=0)
    assert (g0["lat"], g0["lon"], g0["snapped"]) == (32.800, -117.235, False), "no venues loaded yet: the centroid"
    with con:
        for i in range(12):                                       # the bar strip, by the beach
            con.execute(V._INSERT, [f"node/9{i}", f"Bar {i}", f"bar {i}", None, "bar", None, 32.7976 + (i % 3) * 2e-4,
                                    -117.2540 + (i % 4) * 2e-4, "c", None, None, "", "osm", store.now_iso()])
        for i in range(4):                                        # a few scattered inland
            con.execute(V._INSERT, [f"node/8{i}", f"Cafe {i}", f"cafe {i}", None, "cafe", None, 32.80 + i * 3e-3,
                                    -117.23 - i * 1e-3, "c", None, None, "", "osm", store.now_iso()])
    g1 = V.geocode_place("Pacific Beach, San Diego", load_s=0)
    assert g1["snapped"] is True and store.haversine_m(g1["lat"], g1["lon"], 32.7978, -117.2537) < 80, g1
    assert g1["label"] == "Pacific Beach, San Diego, CA" and g1["kind"] == "suburb"
    with con:
        con.execute("DELETE FROM venues")
    g2 = V.geocode_place("Pacific Beach, San Diego", load_s=0)
    assert (g2["lat"], g2["lon"]) == (g1["lat"], g1["lon"]), "once snapped, the place stays put"
    # a neighbourhood the metro gazetteer knows outranks an obscure namesake the geocoder puts first; with rivals in
    # other metros it is still a question
    fresh_db()
    nominatim(lambda path, q: [_place("West Village", 42.3586, -82.9988, 0.366, kind="neighbourhood", city="Detroit", state="US-MI"),
                               _place("West Village", 40.7358, -74.0036, 0.08, kind="neighbourhood", city="New York")])
    wv = V.geocode_place("West Village", load_s=0)
    assert wv["label"] == "West Village, New York, NY" and wv["ambiguous"] is True, wv
    assert any("Detroit" in a["label"] for a in wv["alternatives"]) and wv[:2] == (wv["lat"], wv["lon"])
    assert V.geocode_place("West Village", near=(42.33, -83.05), load_s=0)["label"].startswith("West Village, Detroit")
    # a result that is itself a neighbourhood keeps its own name; a ZIP code snaps around its centre
    con = fresh_db()
    nominatim(lambda path, q: [_place("Gaslamp Quarter", 32.7115, -117.1601, 0.4, kind="quarter", city="San Diego", state="US-CA",
                                      suburb="Downtown San Diego")] if "gaslamp" in (q.get("q") or "").lower() else
              [{"lat": "30.2700", "lon": "-97.7430", "importance": 0.3, "addresstype": "postcode", "name": "78701",
                "boundingbox": ["30.20", "30.34", "-97.80", "-97.68"], "display_name": "78701, Austin",
                "address": {"city": "Austin", "postcode": "78701", "ISO3166-2-lvl4": "US-TX", "country_code": "us"}}])
    assert V.geocode_place("Gaslamp", load_s=0)["label"] == "Gaslamp Quarter, San Diego, CA"
    with con:
        for i in range(10):
            con.execute(V._INSERT, [f"node/7{i}", f"Bar {i}", f"bar {i}", None, "bar", None, 30.2672 + (i % 3) * 2e-4,
                                    -97.7405 + (i % 4) * 2e-4, "c", None, None, "", "osm", store.now_iso()])
    # (2026-11-29) a ZIP is the Census ZCTA point, never Nominatim's, and is not snapped (the A/B: the snap moved 18
    # of 35 metro ZIP points farther from the ZIP's venues)
    z = V.geocode_place("78701", load_s=0)
    assert z["snapped"] is False and (z["lat"], z["lon"]) == (30.27057, -97.74259) and z["label"] == "Austin, TX 78701", z
    # a city-sized result is never snapped
    assert V.densest_point([(1.0, 1.0)] * 3) is None
    pts = [(10.0, 10.0)] * 2 + [(10.01 + i * 1e-4, 10.01) for i in range(8)]
    d = V.densest_point(pts)
    assert abs(d[0] - 10.0104) < 5e-4 and abs(d[1] - 10.01) < 1e-6, d


def test_geocode_round4_alternatives_labels_and_near():
    """Round-4 tester cases, with the candidates Nominatim really returned on 2026-11-09 (importance, kind, place).
    Ambiguous answers list every reading with the top pick first; big-city neighbourhoods are among them; a single
    candidate is never a question; a candidate within 50 km of the caller wins outright; labels carry state or
    country; an exonym does not outrank the place that carries the typed name."""
    fresh_db()
    P = _place
    data = {
        "flushing": [P("Vlissingen", 51.4943, 3.4150, 0.564, kind="municipality", cc="nl", state="NL-ZE", country="Netherlands"),
                     P("Flushing", 40.7654, -73.8174, 0.516, kind="quarter", suburb="Queens", city="New York"),
                     P("Flushing", 43.0631, -83.8511, 0.416, kind="city", state="US-MI", city="Flushing"),
                     P("Flushing", 50.1654, -5.0702, 0.382, kind="village", cc="gb", state="GB-ENG", country="United Kingdom")],
        "ocean beach": [dict(P("Village of Ocean Beach", 40.6468, -73.1570, 0.48, kind="village", town="Islip"), category="boundary"),
                        P("Ocean Beach", 32.7448, -117.2476, 0.382, city="San Diego", state="US-CA"),
                        P("Ocean Beach", -35.0086, 117.3080, 0.341, kind="city_district", cc="au", state="AU-WA",
                          country="Australia", city="Albany")],
        "capitol hill": [P("Capitol Hill", 38.8890, -77.0003, 0.50, city="Washington", state="US-DC"),
                         P("Capitol Hill", 47.6238, -122.3184, 0.414, city="Seattle", state="US-WA"),
                         P("Capitol Hill", 15.2107, 145.7524, 0.41, kind="village", state="US-MP"),
                         P("Capitol Hill", 51.0711, -114.1013, 0.35, cc="ca", state="CA-AB", city="Calgary", country="Canada"),
                         P("Capitol Hill", 39.7359, -104.9799, 0.225, city="Denver", state="US-CO")],
        "financial district": [P("Financial District", 43.6486, -79.3803, 0.425, kind="neighbourhood", cc="ca", state="CA-ON",
                                 city="Toronto", country="Canada"),
                               P("Financial District", 37.8099, -122.2649, 0.41, kind="neighbourhood", city="Oakland", state="US-CA"),
                               P("Financial District", 37.7936, -122.3989, 0.41, kind="quarter", city="San Francisco", state="US-CA"),
                               P("Financial District", 34.0458, -118.2593, 0.368, kind="quarter", city="Los Angeles", state="US-CA"),
                               P("Financial District", 40.7077, -74.0093, 0.08, kind="neighbourhood", city="New York")],
        "springfield": [P("Springfield", 39.7990, -89.6440, 0.613, kind="city", state="US-IL", city="Springfield"),
                        P("Springfield", 42.1019, -72.5887, 0.61, kind="city", state="US-MA", city="Springfield"),
                        P("Springfield", 37.2082, -93.2923, 0.60, kind="city", state="US-MO", city="Springfield")],
        "west village": [P("West Village", 42.3549, -82.9970, 0.366, kind="neighbourhood", city="Detroit", state="US-MI"),
                         P("West Village", 51.8865, -8.6084, 0.147, cc="ie", state="IE-CO", city="Cork", country="Ireland"),
                         P("West Village", 20.3063, 110.1546, 0.147, kind="village", cc="cn", state="CN-GD",
                           city="Zhanjiang City", country="China")],
        "midtown east": [P("Midtown East", 40.7598, -73.9725, 0.08, kind="neighbourhood", city="New York")],
        "les halles": [P("Les Halles", 48.8625, 2.3447, 0.3, kind="quarter", cc="fr", state="FR-75", city="Paris", country="France")],
        "lower east side, new york": [P("Lower East Side", 40.7159, -73.9868, 0.4, kind="neighbourhood", city="New York")],
    }
    nominatim(lambda path, q: data.get((q.get("q") or "").lower(), []))
    G = lambda t, **kw: V.geocode_place(t, load_s=0, **kw)        # noqa: E731
    labels = lambda g: [a["label"] for a in g["alternatives"]]    # noqa: E731

    fl = G("Flushing")                       # was: Vlissingen first, ambiguous -> HTTP 400
    assert fl["label"] == "Flushing, Queens, NY" and fl["ambiguous"] is False, fl
    ob = G("Ocean Beach")
    # (review of #82) US only: Ocean Beach, Australia is no longer a reading
    assert ob["ambiguous"] is True and labels(ob)[:2] == ["Ocean Beach, Islip, NY", "Ocean Beach, San Diego, CA"] and \
        not any("Australia" in x for x in labels(ob)), labels(ob)
    ch = G("Capitol Hill")
    assert ch["ambiguous"] is True and labels(ch)[:3] == ["Capitol Hill, Washington, DC", "Capitol Hill, Seattle, WA",
                                                           "Capitol Hill, Denver, CO"], labels(ch)
    # (review of #82) US states and DC only: Saipan's (a territory) and Calgary's are no longer readings
    assert not any("Mariana" in l or l.endswith(", MP") or "Canada" in l for l in labels(ch)) and len(labels(ch)) == 3
    fd = G("Financial District")
    assert fd["ambiguous"] is True and labels(fd)[0] == "Financial District, New York, NY", labels(fd)
    assert {"Financial District, Los Angeles, CA", "Financial District, Chicago, IL",
            "Financial District, San Francisco, CA"} <= set(labels(fd)), labels(fd)
    sf = next(a for a in fd["alternatives"] if "San Francisco" in a["label"])
    assert abs(sf["lon"] - (-122.3989)) < 1e-3, "San Francisco's, not Oakland's node under San Francisco's name"
    sp = G("Springfield")
    assert sp["ambiguous"] is True and labels(sp)[:3] == ["Springfield, IL", "Springfield, MA", "Springfield, MO"], labels(sp)
    wv = G("West Village")
    assert wv["ambiguous"] is True and labels(wv)[0] == "West Village, New York, NY" == wv["label"], labels(wv)
    assert not any("China" in l or "Ireland" in l for l in labels(wv)), "(review of #82) US only"
    # a single candidate is never ambiguous, with or without an abbreviation
    me = G("Midtown East")
    assert me["ambiguous"] is False and me["alternatives"] == [] and me["label"] == "Midtown East, New York, NY"
    assert store.haversine_m(me["lat"], me["lon"], 40.7549, -73.9712) < 700, me
    les = G("LES")
    assert les["ambiguous"] is False and les["alternatives"] == [] and les["label"].startswith("Lower East Side"), les
    # (review of #82) a place found only abroad is not found (the tool serves the US): never an answer in Paris
    assert G("Les Halles", near=(40.75, -73.98)) is None
    # with `near`, a candidate within 50 km wins outright, whatever its importance
    assert G("Ocean Beach", near=(32.75, -117.16))["label"] == "Ocean Beach, San Diego, CA"
    assert G("Ocean Beach", near=(32.75, -117.16))["ambiguous"] is False
    assert G("Capitol Hill", near=(39.74, -104.99))["label"] == "Capitol Hill, Denver, CO"
    assert G("Flushing", near=(43.0, -83.7))["label"] == "Flushing, MI" and G("Flushing", near=(43.0, -83.7))["ambiguous"] is False
    assert G("Financial District", near=(37.78, -122.41))["label"] == "Financial District, San Francisco, CA"
    # an ambiguous answer never loads the map (that was most of the 7.6 s for "Capitol Hill")
    fresh_db()
    nominatim(lambda path, q: data.get((q.get("q") or "").lower(), []))
    real = V.ensure_venues
    loads = []
    V.ensure_venues = lambda *a, **k: loads.append(a) or {"loaded": 0, "failed": []}
    try:
        for k in data["capitol hill"]:
            k["boundingbox"] = [str(float(k["lat"]) - 0.01), str(float(k["lat"]) + 0.01),
                                str(float(k["lon"]) - 0.01), str(float(k["lon"]) + 0.01)]
        assert V.geocode_place("Capitol Hill")["ambiguous"] is True and loads == []
        assert V.geocode_place("Capitol Hill", near=(47.61, -122.33))["ambiguous"] is False and len(loads) == 1
    finally:
        V.ensure_venues = real
        for k in data["capitol hill"]:
            k.pop("boundingbox", None)


def test_country_of_and_antarctica():
    assert V.country_of(32.7481, -117.1301) == "US" and V.country_of(51.5136, -0.1365) == "GB"
    assert V.country_of(19.4326, -99.1332) == "MX" and V.country_of(48.8566, 2.3522) == "FR"
    assert V.country_of(0.0, -30.0) is None, "open ocean"
    assert V.country_of(-80.0, 0.0) == "AQ"
    fresh_db()                                                    # any network call raises
    r = V.ensure_venues(-80.0, 0.0, 1600, timeout_s=5)
    assert r["failed"] == [] and r["pending"] == [] and r.get("wall_s", 0) < 1.0, "Antarctica: empty at once, no map server"
    assert V.nearby(-80.0, 0.0, 1600) == []


def test_label_prefers_the_known_neighbourhood():
    """Heritage and planning polygons never label a place, cached or not (offline since the review of #80)."""
    con = fresh_db()
    with con:
        con.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (f"places:{V.tile_of(32.7116, -117.1601)}", json.dumps(
            [["Gaslamp Quarter", 32.7115, -117.16014, "quarter"], ["Downtown San Diego", 32.7157, -117.1611, "suburb"],
             ["Asian Pacific Thematic Historic District", 32.7100, -117.1625, "neighbourhood"]])))
    gas = {"neighbourhood": "Asian Pacific Thematic Historic District", "quarter": "Gaslamp Quarter",
           "suburb": "Downtown San Diego", "city": "San Diego", "ISO3166-2-lvl4": "US-CA", "country_code": "us"}
    assert V._hood_from_address(gas)[0] == "Downtown San Diego", "the historic district is never the neighbourhood"
    assert "Historic District" not in V.area_label(32.7116, -117.1601)
    # a label cached before this rule is not served
    with con:
        con.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (V._label_key(32.7116, -117.1601),
                                                                  "Asian Pacific Thematic Historic District, San Diego, CA"))
    assert "Historic District" not in V.area_label(32.7116, -117.1601)
    assert CALLS["nominatim"] == []


def test_branches_siblings_and_duplicates():
    """A deal goes to the branch at its address, never to a sister venue that only shares a word, and a venue the
    geocoder cannot place is put on its street from the numbered venues already there."""
    con = fresh_db()

    def add(vid_, name, lat, lon, addr="", site=None, src="osm"):
        with con:
            con.execute(V._INSERT, [vid_, name, V._brands.norm_name(name), None, "restaurant", None, lat, lon,
                                    store.cell_of(lat, lon), site, None, addr, src, store.now_iso()])
    add("node/1", "La Puerta", 32.7111, -117.1612, "560 4th Avenue", "https://lapuertasd.com/")       # Gaslamp
    add("node/2", "La Puerta", 32.7203, -117.1690, "", "https://lapuertasd.com/")                      # another branch, no address
    centre = (32.7190, -117.1680)                                   # the search is centred by the second branch
    M = lambda name, addr=None: V.match_venue(name, addr, centre[0], centre[1], 1900)  # noqa: E731
    V._nominatim = _no_net
    assert M("La Puerta")["venue_id"] == "node/2", "no address: the nearest branch"
    assert M("La Puerta", "560 Fourth Ave, San Diego")["venue_id"] == "node/1", "the address names the Gaslamp branch"
    # the address is on neither branch's record: placed by the geocoder, the branch next to it wins
    add("node/3", "Taco Loco", 32.7150, -117.1600, "")
    add("node/4", "Taco Loco", 32.7230, -117.1700, "")
    k = V._addr_key("800 5th Ave")                    # (review of #80) an address geocoded before 2026-11-27: cached
    with con:
        con.execute("INSERT INTO meta VALUES (?,?)", (f"geo:addr:{k[0]} {k[1]}|{store.cell_of(*centre)}", "[32.7151, -117.1601]"))
    assert M("Taco Loco", "800 5th Ave")["venue_id"] == "node/3"
    # sister venues at one address: a shared word is not a match
    add("node/10", "Olive & Finch", 32.7170, -117.1650, "1490 16th Street", "https://www.oliveandfinch.com")
    V._nominatim = _no_net
    assert V.name_score("Little Finch", "Olive & Finch") < V.MATCH_MIN and V._own_words("Little Finch", "Olive & Finch")
    nominatim(lambda p, q: [])
    got = M("Little Finch", "1490 16th Street")
    assert got is None or got["venue_id"] != "node/10", "Little Finch is not Olive & Finch"
    assert M("Olive and Finch", "1490 16th St")["venue_id"] == "node/10"
    # a wrong street number for the only same-named venue: taken when the address cannot be placed elsewhere ...
    add("node/20", "The Rusty Anchor", 32.7180, -117.1660, "400 Dock Road")
    nominatim(lambda p, q: [])
    assert M("Rusty Anchor", "12 Other Street")["venue_id"] == "node/20"
    # ... and a new branch when it can be placed, away from the one on the map
    k = V._addr_key("77 Far Street")                  # (review of #80) placed from the cache, not a lookup
    with con:
        con.execute("INSERT INTO meta VALUES (?,?)", (f"geo:addr:{k[0]} {k[1]}|{store.cell_of(*centre)}", "[32.7260, -117.1600]"))
    b = M("Rusty Anchor", "77 Far Street")
    assert b["venue_id"].startswith("agent/") and store.haversine_m(b["lat"], b["lon"], 32.7260, -117.1600) < 5
    # a venue the map lacks, at an address the geocoder does not know: placed between its numbered neighbours
    add("node/30", "Alpha Cafe", 32.7200, -117.1300, "2900 Beech Street")
    add("node/31", "Omega Cafe", 32.7200, -117.1280, "3100 Beech Street")
    nominatim(lambda p, q: [])
    e = V.match_venue("Encontro", "3000 Beech St, San Diego, CA", 32.7200, -117.1290, 1900)
    assert e and e["source"] == "agent" and abs(e["lon"] - (-117.1290)) < 2e-4 and abs(e["lat"] - 32.7200) < 1e-4, e
    assert V.match_venue("Nowhere Bar", "55 Unknown Road", 32.7200, -117.1290, 1900) is None, "no numbered neighbour: not made"
    # duplicates: the same name within 60 m is one venue; its deals move to the map's own entry
    add("agent/aa", "Alpha Cafe", 32.72003, -117.13003, "2900 Beech St", src="agent")
    with con:
        con.execute("INSERT INTO deals (deal_id, scope, venue_id, title, trust) VALUES ('d1','venue','agent/aa','$5 lattes before 9am','reported')")
    dry = V.merge_duplicate_venues(dry_run=True)
    assert dry["groups"] == 1 and dry["deals_moved"] == 1 and con.execute("SELECT venue_id FROM deals").fetchone()[0] == "agent/aa"
    out = V.merge_duplicate_venues()
    assert out["groups"] == 1 and out["venues_merged"] == 1 and out["deals_moved"] == 1, out
    assert con.execute("SELECT venue_id FROM deals").fetchone()[0] == "node/30"
    assert con.execute("SELECT COUNT(*) FROM venues WHERE venue_id='agent/aa'").fetchone()[0] == 0
    assert V.merge_duplicate_venues()["groups"] == 0, "idempotent"
    # the same name at the same street address, geocoded 75 m away, is the same venue too; a namesake 75 m off is not
    add("agent/bb", "Omega Cafe", 32.72000, -117.12720, "3100 Beech St", src="agent")
    add("agent/cc", "Alpha Cafe", 32.72065, -117.13000, "", src="agent")
    assert store.haversine_m(32.72, -117.1280, 32.72, -117.1272) > 60
    out = V.merge_duplicate_venues()
    assert out["venues_merged"] == 1 and con.execute("SELECT COUNT(*) FROM venues WHERE venue_id='agent/bb'").fetchone()[0] == 0
    assert con.execute("SELECT COUNT(*) FROM venues WHERE venue_id='agent/cc'").fetchone()[0] == 1


def test_opening_hours_past_midnight_kept():
    """OSM writes closing after midnight as "11:00-26:00" too (274 venues): the map layer stores the tag as it is,
    and the discovery side reads it as closing at 2am."""
    r = V._row_from_element(el(77, "Late Bar", LAT, LON, amenity="bar", opening_hours="Mo-Su 11:00-26:00"), store.now_iso())
    assert r["opening_hours"] == "Mo-Su 11:00-26:00"
    r = V._row_from_element(el(78, "Later Bar", LAT, LON, amenity="bar", opening_hours="Fr-Sa 10:30-25:00; Su-Th 10:30-23:00"), store.now_iso())
    assert r["opening_hours"] == "Fr-Sa 10:30-25:00; Su-Th 10:30-23:00"
    from dealfinder.atlas import discover
    assert discover.open_span("Mo-Su 11:00-26:00") == (660, 1560)
    assert discover.open_span("Fr-Sa 10:30-25:00; Su-Th 10:30-23:00") == (630, 1500)
    assert discover.open_span("Mo-Su 17:00-02:00") == (1020, 1560) and discover.open_span("24/7") == (0, 1440)
    assert discover.open_span("Mo-Fr 11:00-99:00") is None, "not a time"


_REAL_OVERPASS = V._overpass_request

def test_round4_one_business_two_names_merge():
    """Round 3: one venue under two names was served twice (The Whiskey / The Whiskey on Grand, Fools Gold / Fools
    Gold NYC, Eureka / Eureka! Austin). Same website next door, one name the other's leading words: one venue.
    Neighbours with a word of their own each, or different sites, stay two."""
    con = fresh_db()

    def add(vid_, name, lat, lon, addr="", site=None, src="osm"):
        with con:
            con.execute(V._INSERT, [vid_, name, V._brands.norm_name(name), None, "bar", None, lat, lon,
                                    store.cell_of(lat, lon), site, None, addr, src, store.now_iso()])

    def deal_at(did, vid_):
        with con:
            con.execute("INSERT INTO deals (deal_id, scope, venue_id, title, trust, status) VALUES (?,?,?,?,?,?)",
                        (did, "venue", vid_, "Happy hour 4-7pm: $5 drafts", "confirmed", "active"))
    add("node/1", "The Whiskey", 40.71089, -73.95037, "", "https://thewhiskeyog.com")
    add("geo/aa", "The Whiskey on Grand", 40.71077, -73.95035, "524 Grand St", "https://thewhiskeyog.com/")
    add("node/2", "Eureka", 30.26776, -97.74126, "", "http://eurekarestaurantgroup.com/blog/locations/austin/")
    add("agent/bb", "Eureka! Austin", 30.26791, -97.74121, "200 E 6th St, Austin, TX 78701", "http://eurekarestaurantgroup.com", src="agent")
    add("node/3", "Park Street Cantina", 39.97215, -83.00484, "491 Park Street", "https://parkst.example")
    add("node/4", "Park Street Tavern", 39.97236, -83.00482, "501 Park Street", "https://parkst.example")
    add("node/5", "Fools Gold", 40.72308, -73.98979, "145 East Houston Street", "https://www.foolsgoldnyc.com/")
    add("node/6", "Fools Gold NYC", 40.7400, -73.98979, "", "https://www.foolsgoldnyc.com/")      # 1.9 km away: a branch
    for i, vid_ in enumerate(("node/1", "geo/aa", "node/2", "agent/bb", "node/3", "node/4", "node/5", "node/6")):
        deal_at(f"d{i}", vid_)
    assert V._leading_name("Eureka", "Eureka! Austin") and V._leading_name("The Whiskey on Grand", "The Whiskey")
    assert not V._leading_name("Park Street Cantina", "Park Street Tavern")
    out = V.merge_duplicate_venues()
    owner = {r["deal_id"]: r["venue_id"] for r in con.execute("SELECT deal_id, venue_id FROM deals")}
    assert owner["d0"] == owner["d1"] == "node/1", (owner, out)          # the map's own node keeps the deals
    assert owner["d2"] == owner["d3"] == "node/2", owner
    assert con.execute("SELECT 1 FROM venues WHERE venue_id='agent/bb'").fetchone() is None, "the agent-made twin is removed"
    assert owner["d4"] == "node/3" and owner["d5"] == "node/4", "sister venues with a word of their own stay apart"
    assert owner["d6"] == "node/5" and owner["d7"] == "node/6", "the same site 1.9 km away is another branch"


def test_two_records_of_one_place_and_the_neighbours_that_are_not():
    con = fresh_db()
    with con:
        con.execute("INSERT OR REPLACE INTO meta (k, v) VALUES (?,?)", (f"places:{V.tile_of(40.73, -73.98)}",
                                                                        json.dumps([["Harlem", 40.73, -73.98]])))

    def v(vid_, name, addr="", site="https://x.example", m=0.0, **kw):
        return {"venue_id": vid_, "name": name, "addr": addr, "website": site, "lat": 40.73 + m / 111_195, "lon": -73.98, **kw}
    a1, a2 = "510 East 11th Street, New York", "510 E 11th St, New York, NY 10009"
    same = [(v("n", "11th St. Bar", a1), v("m", "11th Street Bar", a2, None, 5)),             # one address, no site
            (v("n", "Phebe\u2019s Tavern", a1), v("m", "Phebes", a2, "http://www.x.example/", 3)),
            (v("n", "Goog Thai Cook Shop"), v("m", "Goog Thai Cook Shop", a1, m=2)),          # one site, one address stated
            (v("n", "High Grain Brewing"), v("m", "HighGrain Brewing", m=60)),
            (v("n", "Lido", a1), v("m", "Lido Harlem", a2)), (v("n", "Lido"), v("m", "Lido Restaurant", m=30))]
    apart = [("two street numbers", v("n", "Illegal Tom's", "1610 16th Street"), v("m", "Illegal Tom's", "1530 16th Street", m=40)),
             ("two units", v("n", "Kiosk", "9 Mall Road Ste 2"), v("m", "Kiosk", "9 Mall Road Ste 7")),
             ("two pages of one site", v("n", "Vista", site="https://x.example/north"), v("m", "Vista", site="https://x.example/south")),
             ("hotel bars", v("n", "Terrace Lounge", a1), v("m", "Lobby Lounge", a2)),
             ("sister rooms", v("n", "Juniper Bar", a1), v("m", "Juniper Cafe", a2)),
             ("a unit's own name", v("n", "Caroline", a1), v("m", "Upstairs at Caroline", a2)),
             ("a word of its own", v("n", "Trench", a1), v("m", "Trench Annex", a2)),
             ("a food hall and its stall", v("n", "Moo Bar", a1), v("m", "Milk Market", a2)),
             ("only the name", v("n", "Fan Fare", site=None), v("m", "Fan Fare", site=None, m=20)),
             ("a longer name with no shared site", v("n", "Lido", a1, None), v("m", "Lido Bar", a2)),
             ("a longer name further off", v("n", "Lido", a1), v("m", "Lido Bar", a2, m=60)),
             ("same name, too far", v("n", "Vista"), v("m", "Vista", m=200)),
             ("a chain's branches without an address", v("n", "Starbucks", brand_key="starbucks"),
              v("m", "Starbucks", m=60, brand_key="starbucks"))]
    for a, b in same:
        assert V.same_place(con, a, b) and V.same_place(con, b, a), (a["name"], b["name"])
    for why, a, b in apart:
        assert not V.same_place(con, a, b) and not V.same_place(con, b, a), why
    # the map's entry stands, whatever the order; each record is compared with it only, so places do not chain
    row = [v("geo/1", "Vista", a1), v("node/2", "Vista"), v("node/3", "Vista", m=140), v("node/4", "Vista", m=280)]
    for rows in (row, row[::-1]):
        assert {k: u["venue_id"] for k, u in V.one_place(con, rows).items()} == {"geo/1": "node/2", "node/3": "node/2"}


def test_round5_site_hours_closures_and_name_keys():
    """Round 4 tester findings (2026-11-09): deals served "on" at venues that were shut. OpenStreetMap had hours for
    870 of the 1,441 venues holding deals; the rest come from the venue's own page, in OSM syntax."""
    H = V.hours_from_page
    # visible hours blocks, as the real pages write them
    assert H("<h3>Hours</h3><p>Monday - Thursday: 11am - 9pm</p><p>Friday - Saturday 11am - 10pm</p><p>Sunday: 10am-9pm</p>") == \
        "Mo-Th 11:00-21:00; Fr-Sa 11:00-22:00; Su 10:00-21:00"
    # 50 Burger, Salida: closed Tuesdays (served "on now" on a Tuesday)
    assert H("<p>50 BURGER HOURS</p><p>Sunday 12p-8p</p><p>Monday 12p-8p</p><p>Tuesday CLOSED</p><p>Wednesday 12p-8p</p>"
             "<p>Thursday 12p-8p</p><p>Fri. &amp; Sat. 12p-8p</p>") == "Mo 12:00-20:00; Tu off; We-Su 12:00-20:00"
    # Firehouse PB: closed Monday and Tuesday; a block that lists Wed-Sun says so by omission
    assert H("<p>HOURS</p><p>Wed-Sun 11:30am-8pm<br>Closed Monday &amp; Tuesday</p>") == "Mo-Tu off; We-Su 11:30-20:00"
    # Sushi Deli: closed 2:30-5 on weekdays (two spans a day)
    assert H("<p>Hours: Mon-Thu 11:30am-2:30pm, 5pm-9pm</p><p>Fri 11:30am-10pm</p><p>Sat 12pm-10pm</p><p>Sun 12pm-9pm</p>") == \
        "Mo-Th 11:30-14:30,17:00-21:00; Fr 11:30-22:00; Sa 12:00-22:00; Su 12:00-21:00"
    # a close after midnight, a missing am/pm read the believable way, "(noon)", "pm-ish", a day list with a range
    assert H("<p>Monday-Friday 5-2am, Saturday &amp; Sunday 2pm-2am</p>") == "Mo-Fr 17:00-02:00; Sa-Su 14:00-02:00"
    assert H("<p>operating hours</p><p>mon-thu: 5:00 pm - 11:30 pm</p><p>fri: 5:00 pm - 2:00 am</p>"
             "<p>sat: 12:00 pm (noon) - 2:00 am</p><p>sun: 12:00 pm (noon) - 11:00 pm</p>") == \
        "Mo-Th 17:00-23:30; Fr 17:00-02:00; Sa 12:00-02:00; Su 12:00-23:00"
    assert H("<p>hours &amp; location</p><p>closed mondays! sunday, tues-thursday 5pm-2am friday &amp; saturday 5pm-3am</p>") == \
        "Mo off; Tu-Th 17:00-02:00; Fr-Sa 17:00-03:00; Su 17:00-02:00"            # Palmetto: Sunday was read as closed
    assert H("<p>hours</p><p>open daily!</p><p>monday - 4pm - close</p><p>tuesday - thursday 2pm - close</p><p>friday 12p - close</p>"
             "<p>saturday 11am - 2am</p><p>sunday 9:30am - close</p>") == "Mo 16:00+; Tu-Th 14:00+; Fr 12:00+; Sa 11:00-02:00; Su 09:30+"
    # the result is what serving already parses (rank.opening_spans): closed days are closed, 2am is past midnight
    from dealfinder.atlas import rank
    spec = H("<p>HOURS</p><p>Wed-Sun 11:30am-8pm<br>Closed Monday &amp; Tuesday</p>")
    assert rank.opening_spans(spec, 0) == [] and rank.opening_spans(spec, 1) == [] and rank.opening_spans(spec, 2) == [(690, 1200)]
    assert rank.opening_spans("Mo-Fr 17:00-02:00; Sa-Su 14:00-02:00", 4) == [(1020, 120)]
    # NOT opening hours: a happy hour's schedule, a line with prices, a single day, an unreadable day inside the block
    assert H("<p>Happy Hour</p><p>Monday - Friday 3pm - 6pm</p>") is None
    assert H("<p>any slice &amp; a pint $7 sun.-thurs. from 2pm-5pm!</p>") is None
    assert H("<p>“hoppy hour”, 7 days a week from 2-6pm, $2 off all draught beer</p>") is None        # Hillcrest Brewing
    assert H("<p>Hours</p><p>Mon-Thu 4pm-10pm</p><p>Fri 4pm-11pm</p><p>Sat: whenever</p>") is None
    # two locations on one page with different hours: nothing is taken
    assert H("<p>Gaslamp: Mon-Fri 11am-10pm Sat-Sun 9am-10pm</p>" + "<p>about us text</p>" * 12 +
             "<p>La Jolla: Mon-Fri 12pm-9pm Sat-Sun 10am-9pm</p>") is None
    # JSON-LD (schema.org) is read first; a group's page with several businesses needs this venue's street number
    ld = ('<script type="application/ld+json">{"@type":"Restaurant","address":{"streetAddress":"%s"},"openingHoursSpecification":'
          '[{"dayOfWeek":["Wednesday","Thursday","Friday","Saturday","Sunday"],"opens":"%s","closes":"21:00"}]}</script>')
    assert H(ld % ("12 Main St", "11:00")) == "Mo-Tu off; We-Su 11:00-21:00"
    two = ld % ("12 Main St", "11:00") + ld % ("99 Oak Ave", "16:00")
    assert H(two) is None and H(two, "99 Oak Avenue, Town") == "Mo-Tu off; We-Su 16:00-21:00"
    assert H('<script type="application/ld+json">{"@type":"BarOrPub","openingHours":["Mo-Th 16:00-02:00","Fr-Su 12:00-02:00"]}</script>') \
        == "Mo-Th 16:00-02:00; Fr-Su 12:00-02:00"
    # a temporary closure the page announces (High Side!, Salida: "closed Nov 9-16", its deals were served as on)
    c = V.closure_from_page("<p>We will be closed from Monday, November 9 through Sunday, November 16.</p>", "2026-11-09")
    assert c and c[:2] == ("2026-11-09", "2026-11-16"), c
    assert V.closure_from_page("<p>We were closed from October 1 through October 7.</p>", "2026-11-09") is None      # over
    assert V.closure_from_page("<p>Closed Mondays</p>", "2026-11-09") is None
    # closed weekdays with no full hours block (Harbor Fish Cafe: "our hours: open- 11am close- sunset closed tuesdays")
    assert V.closed_days_from_page("<p>our hours:</p><p>open- 11am</p><p>close- sunset</p><p>closed tuesdays</p>") == [1]
    assert V.closed_days_from_page("<p>monday</p><p>grilled fish salad $15.99</p><p>tuesday</p><p>~gone fishin'~ closed</p>") == [1]

    # stored where the map has none, marked site-sourced, kept across a tile refresh, replaced when the map gains hours
    con = fresh_db()
    serve([el(1, "No Hours Bar", LAT, LON), el(2, "Mapped Hours Bar", LAT, LON + 0.001, opening_hours="Mo-Su 12:00-23:00")])
    V.ensure_venues(LAT, LON, 1000)
    oh = lambda i: con.execute("SELECT opening_hours FROM venues WHERE venue_id=?", (f"node/{i}",)).fetchone()["opening_hours"]  # noqa: E731
    with con:
        assert V.set_site_hours(con, "node/1", "Mo-Tu off; We-Su 11:30-20:00", "https://nohours.example/")
        assert not V.set_site_hours(con, "node/2", "Mo-Su 12:00-22:30", "https://mapped.example/"), "hours that agree stay the map's"
        assert not V.set_site_hours(con, "node/1", "garbage", "https://nohours.example/")
    assert oh(1) == "Mo-Tu off; We-Su 11:30-20:00" and oh(2) == "Mo-Su 12:00-23:00"
    assert V.hours_source(con, "node/1") == "site" and V.hours_source(con, "node/2") == "osm"
    # the map and the page disagree (round 4: a bar mapped open to 4am that shuts at midnight on Mondays; map hours
    # "Mo-Th 23:30-22:30"): the page's hours are stored, the map's are kept in the mark
    assert V.hours_differ("Mo-Su 12:00-04:00", "Mo 12:00-00:00; Tu-Su 12:00-04:00") and not V.hours_differ("Mo-Su 12:00-23:00", "Mo-Su 12:00-22:30")
    assert V.hours_differ("Mo-Th 23:30-22:30", "Mo-Th 11:30-22:30; Fr-Su 11:30-23:30") and V.hours_differ("Mo-Su 16:00-23:00", "Mo-Su 11:30-23:00")
    with con:
        con.execute("INSERT INTO venues (venue_id, name, lat, lon, cell, opening_hours, source) VALUES ('node/9','Horny Ram',?,?,?,?,'osm')",
                    (LAT, LON + 0.003, store.cell_of(LAT, LON + 0.003), "Mo-Su 12:00-04:00"))
        assert V.set_site_hours(con, "node/9", "Mo 12:00-00:00; Tu-Su 12:00-04:00", "https://ram.example/")
    assert oh(9) == "Mo 12:00-00:00; Tu-Su 12:00-04:00" and V.hours_source(con, "node/9") == "site"
    assert json.loads(con.execute("SELECT v FROM meta WHERE k='hours:node/9'").fetchone()["v"])["osm"] == "Mo-Su 12:00-04:00"
    assert json.loads(con.execute("SELECT v FROM meta WHERE k='hours:node/1'").fetchone()["v"])["src"] == "site"
    tile = V.tile_of(LAT, LON)
    with con:
        con.execute("UPDATE venue_tiles SET fetched_at='2020-01-01T00:00:00+00:00' WHERE tile=?", (tile,))
    V.ensure_venues(LAT, LON, 1000)                       # the map still has no hours for node/1
    assert oh(1) == "Mo-Tu off; We-Su 11:30-20:00", "site-read hours survive the refresh"
    with con:
        assert V.set_site_hours(con, "node/1", "Mo-Su 11:30-20:00", "https://nohours.example/"), "a newer site read replaces an older one"
        con.execute("UPDATE venue_tiles SET fetched_at='2020-01-01T00:00:00+00:00' WHERE tile=?", (tile,))
    serve([el(1, "No Hours Bar", LAT, LON, opening_hours="Tu-Su 12:00-22:00"), el(2, "Mapped Hours Bar", LAT, LON + 0.001)])
    V.ensure_venues(LAT, LON, 1000)
    assert oh(1) == "Mo-Su 11:30-20:00" and V.hours_source(con, "node/1") == "site", "the page's hours stand while the map disagrees"
    assert json.loads(con.execute("SELECT v FROM meta WHERE k='hours:node/1'").fetchone()["v"])["osm"] == "Tu-Su 12:00-22:00"
    with con:
        con.execute("UPDATE venue_tiles SET fetched_at='2020-01-01T00:00:00+00:00' WHERE tile=?", (tile,))
    serve([el(1, "No Hours Bar", LAT, LON, opening_hours="Mo-Su 11:00-20:00"), el(2, "Mapped Hours Bar", LAT, LON + 0.001)])
    V.ensure_venues(LAT, LON, 1000)
    assert oh(1) == "Mo-Su 11:00-20:00" and V.hours_source(con, "node/1") == "osm", "once the map agrees its value stands and the mark goes"

    # what a page changed is kept; a doubted reading, another page and the map are no change of the place's
    con = fresh_db()
    changes = lambda: [tuple(r) for r in con.execute("SELECT before, after, url FROM place_change ORDER BY change_id")]  # noqa: E731
    with con:
        con.execute("INSERT INTO venues (venue_id, name, lat, lon, cell, source) VALUES ('node/5','Moved Hours',?,?,?,'osm')",
                    (LAT, LON, store.cell_of(LAT, LON)))
        A, B, C, D = "Mo-Su 11:00-20:00", "Mo-Su 11:00-22:00", "Mo-Su 09:00-15:00", "Mo-Su 10:00-22:00"
        for spec, url, sure in ((A, "https://h.example/", None), (A, "https://h.example/", True), (B, "https://h.example/", None),
                                (C, "https://h.example/", False), (B, "https://h.example/", None), (D, "https://h.example/visit", None)):
            V.set_site_hours(con, "node/5", spec, url, sure)
    assert changes() == [(A, B, "https://h.example/")], changes()
    with con:       # page and map agreed first: the page's own words are what changed
        con.execute("DELETE FROM place_change")
        con.execute("INSERT INTO venues (venue_id, name, lat, lon, cell, source, opening_hours) VALUES ('node/6','Agreed',?,?,?,'osm',?)",
                    (LAT, LON, store.cell_of(LAT, LON), "Mo-Su 11:00-20:30"))
        for spec, sure in ((A, None), (B, True)):
            V.set_site_hours(con, "node/6", spec, "https://h.example/", sure)
    assert [c[:2] for c in changes()] == [(A, B)], changes()

    # one business mapped under two spellings: abbreviation-folded name keys (11th St. Bar / 11th Street Bar, 5 m apart)
    assert V.name_key("11th St. Bar") == V.name_key("11th Street Bar") and V.name_key("Phebe’s Tavern") == V.name_key("Phebes")
    assert V.name_key("Fourth Avenue Pub") == V.name_key("4th Ave Pub") and V.name_key("St. Mazie") == V.name_key("Saint Mazie")
    assert V.name_key("The Whiskey") != V.name_key("The Whiskey Brooklyn") and V.name_key("Crave Fishbar") != V.name_key("Crave Sushi Bar")
    con = fresh_db()
    with con:
        for vid, name, dlat, addr in (("node/1", "11th Street Bar", 0.0, "510 East 11th Street"),
                                      ("geo/1", "11th St. Bar", 0.00004, "510 East 11th Street, New York"),
                                      ("node/2", "Crave Fishbar", 0.002, "945 2nd Avenue"), ("node/3", "Crave Sushi Bar", 0.00205, "947 2nd Avenue")):
            con.execute("INSERT INTO venues (venue_id, name, norm_name, lat, lon, cell, addr, source) VALUES (?,?,?,?,?,?,?,?)",
                        (vid, name, name.lower(), LAT + dlat, LON, store.cell_of(LAT + dlat, LON), addr, "osm"))
        for did, vid in (("a", "node/1"), ("b", "geo/1"), ("c", "node/2"), ("d", "node/3")):
            con.execute("INSERT INTO deals (deal_id, scope, venue_id, title, trust) VALUES (?,?,?,?,?)", (did, "venue", vid, "x", "confirmed"))
    out = V.merge_duplicate_venues()
    owner = {r["deal_id"]: r["venue_id"] for r in con.execute("SELECT deal_id, venue_id FROM deals")}
    assert owner["a"] == owner["b"] == "node/1", (owner, out)
    assert owner["c"] == "node/2" and owner["d"] == "node/3", "sister restaurants next door stay two venues"



def test_round6_hours_statements_marks_and_doubt():
    """Round 6: a page can state its hours twice and differently; a group's page lists several venues; hours that
    the map contradicts are stored as doubtful, hours the map agrees with stay the map's with a mark."""
    ld = ('<script type="application/ld+json">{"@type":"Restaurant","openingHoursSpecification":['
          '{"dayOfWeek":["Monday","Tuesday","Wednesday","Thursday"],"opens":"16:00","closes":"02:00"},'
          '{"dayOfWeek":["Friday","Saturday","Sunday"],"opens":"10:00","closes":"02:00"}]}</script>')
    text = "<h3>Hours</h3><p>Sun-Wed</p><p>7am-12am</p><p>Thurs</p><p>7am-2am</p><p>Fri-Sat</p><p>7am-3am</p>"
    spec, sure = V.hours_read(ld + text)
    assert sure is False and spec.startswith("Mo-We 07:00-00:00"), (spec, sure)        # Lost Lake: the visible block, not sure
    assert V.hours_read(text) == (spec, None)                                          # stated once: nothing to check against
    same = ('<script type="application/ld+json">{"@type":"Restaurant","openingHoursSpecification":['
            '{"dayOfWeek":["Monday","Tuesday","Wednesday","Thursday","Friday","Saturday","Sunday"],"opens":"11:00","closes":"21:00"}]}</script>'
            "<h3>Hours</h3><p>Monday - Sunday 11am - 9pm</p>")
    assert V.hours_read(same) == ("Mo-Su 11:00-21:00", True)
    # a group's page: each venue's address, then its hours; an aside between the days and the times (Rondo)
    group = ("<div>Rondo | 224 Broadway E, Seattle, WA 98102</div><p>Hours</p><p>Wednesday - Monday (closed on Tuesday)</p>"
             "<p>11:30am - 9:00pm (last call)</p><div>Tamari Bar | 500 E Pine St, Seattle</div><p>Hours</p>"
             "<p>Tuesday - Sunday (closed on Monday)</p><p>5:00pm - 11:00pm (last call)</p>"
             "<div>Gyo Gyo En | 2028 8th Ave, Seattle</div><p>Hours</p><p>Monday - Sunday</p><p>11:00am - 9:00pm</p>")
    assert V.hours_from_page(group, "224 Broadway East, Seattle") == "Mo 11:30-21:00; Tu off; We-Su 11:30-21:00"
    assert V.hours_from_page(group, "500 East Pine Street") == "Mo off; Tu-Su 17:00-23:00"
    assert V.hours_from_page(group, "99 Elsewhere Road") is None, "never another venue's block"
    # a block under ANOTHER address is not this venue's, even when it is the only one that parses
    assert V.hours_from_page("<div>Sister Bar | 2028 8th Ave</div><p>Hours</p><p>Monday - Sunday 11am - 9pm</p>", "224 Broadway East") is None
    # brunch is a meal block: joined with dinner, and overlapping spans of a day become one
    meals = ("<h3>Hours</h3><p>Dinner</p><p>Tuesday - Saturday 4:30 pm - 11:00 pm</p><p>Sunday 4:30 pm - 8:30pm</p>"
             "<p>Brunch</p><p>Saturday &amp; Sunday 10:30am - 3:00 pm</p>")
    assert V.hours_from_page(meals) == "Mo off; Tu-Fr 16:30-23:00; Sa 10:30-15:00,16:30-23:00; Su 10:30-15:00,16:30-20:30"
    # columns of a table ("5pm to 9pm | 5pm to 10pm") are not one day's hours; a range split over two cells is one range
    assert V._hours_from_text("<p>Sunday Monday thru Wednesday Thursday thru Saturday</p><p>5pm to 9pm</p><p>5pm to 10pm</p><p>5pm to 11pm</p>") is None
    assert V.hours_from_page("<p>Hours</p><p>Monday -</p><p>Friday</p><p>11:00am - late</p><p>Saturday &amp; Sunday</p><p>10am - late</p>") \
        == "Mo-Fr 11:00+; Sa-Su 10:00+"
    # "4:30pm to 12pm" at an evening venue is midnight
    assert "16:30-00:00" in V.hours_from_page("<p>Hours</p><p>Mon 4:30pm to 11pm</p><p>Tue 4:30pm to 11pm</p><p>Wed 4:30pm to 12pm</p>"
                                              "<p>Thu 4:30pm to 12pm</p><p>Fri 4:30pm to 3am</p><p>Sat 4:30pm to 3am</p>")
    assert V.closed_days_from_page("<p>Mon-Tues: Closed</p><p>Wed: 4pm - 12am</p>") == [0, 1]
    assert V.closed_days_from_page("<p>Monday</p><p>-closed-</p><p>Tuesday - Thursday: 5 - 10pm</p>") == [0]

    con = fresh_db()
    serve([el(1, "No Hours Bar", LAT, LON), el(2, "Mapped Bar", LAT, LON + 0.001, opening_hours="Mo-Su 12:00-23:00"),
           el(3, "Mapped Other", LAT, LON + 0.002, opening_hours="Mo-Su 10:00-22:00")])
    V.ensure_venues(LAT, LON, 1000)
    oh = lambda i: con.execute("SELECT opening_hours FROM venues WHERE venue_id=?", (f"node/{i}",)).fetchone()["opening_hours"]  # noqa: E731
    with con:
        assert V.set_site_hours(con, "node/1", "Mo-Tu off; We-Su 11:30-20:00", "https://a.example/", None, [0, 1])
        assert not V.set_site_hours(con, "node/2", "Mo-Su 12:00-22:30", "https://b.example/")
        assert V.set_site_hours(con, "node/3", "Mo-Su 16:00-02:00", "https://c.example/")       # one statement against the map
    m1, m2, m3 = (V.hours_mark(con, f"node/{i}") for i in (1, 2, 3))
    assert m1["src"] == "site" and m1["closed"] == [0, 1] and not m1.get("doubt")
    assert m2["src"] == "osm" and m2["agree"] == "site" and oh(2) == "Mo-Su 12:00-23:00"
    assert m3["src"] == "site_doubt" and m3["doubt"] is True and m3["why"] == "differs_from_map" and m3["osm"] == "Mo-Su 10:00-22:00"
    assert oh(3) == "Mo-Su 16:00-02:00" and V.hours_source(con, "node/3") == "site" and V.hours_source(con, "node/2") == "osm"
    with con:
        assert V.set_site_hours(con, "node/3", "Mo-Su 16:00-02:00", "https://c.example/", True)  # stated twice alike: believed
        assert V.hours_mark(con, "node/3")["src"] == "site"
        assert V.set_site_hours(con, "node/1", "Mo-Tu off; We-Su 11:30-20:00", "https://a.example/", False)
        assert V.hours_mark(con, "node/1")["why"] == "page_statements_differ"
        # a deal-window doubt: set, kept apart from other doubts, cleared
        assert V.set_hours_doubt(con, "node/3", "deal_window:abc") and V.hours_mark(con, "node/3")["src"] == "site_doubt"
        assert V.set_hours_doubt(con, "node/3", None) and V.hours_mark(con, "node/3")["src"] == "site"
        assert not V.set_hours_doubt(con, "node/1", "deal_window:abc"), "a doubt of another kind stands"
        assert V.set_hours_doubt(con, "node/2", "deal_window:x") and V.hours_mark(con, "node/2") == {**m2, "doubt": True, "why": "deal_window:x"}
        assert V.set_hours_doubt(con, "node/2", None) and V.hours_mark(con, "node/2") == m2, "the agreement mark survives"


def test_round6_brand_keys_and_misplaced_venues():
    """Round 6: multi-branch names the map does not tag get a brand_key (sibling / shared site / branch page /
    frequency); a geocoded venue far from the map's entry of the same name and address is merged into it."""
    con = fresh_db()
    els = [el(i, "Bareburger", LAT + 0.02 * i, LON, website=f"https://bareburger.com/locations/b{i}") for i in range(1, 4)]
    els += [el(10 + i, "Joe & The Juice", LAT + 0.02 * i, LON + 0.1, brand="Joe & The Juice") for i in range(1, 4)]
    els += [el(20, "Joe & The Juice", LAT, LON + 0.1), el(21, "Sakura", LAT, LON + 0.2), el(22, "Sakura", LAT + 0.05, LON + 0.2),
            el(30, "Eureka!", LAT, LON + 0.3, website="https://eurekarestaurantgroup.com/blog/locations/austin/"),
            el(31, "Lone Taqueria", LAT, LON + 0.31, website="https://lonetaqueria.example/"),
            el(40, "Wiki Tagged", LAT, LON + 0.4, brand__wikidata="Q1")]
    serve(els)
    V.ensure_venues(LAT + 0.03, LON + 0.15, 60000)
    bk = {r["name"] + "/" + r["venue_id"]: r["brand_key"] for r in con.execute("SELECT venue_id, name, brand_key FROM venues")}
    assert all(bk[f"Bareburger/node/{i}"] == "bareburger" for i in (1, 2, 3)), bk                 # the same own site in three cells
    assert bk["Joe & The Juice/node/20"] == bk["Joe & The Juice/node/11"] and bk["Joe & The Juice/node/20"]     # a tagged sibling
    assert bk["Sakura/node/21"] is None and bk["Sakura/node/22"] is None and bk["Lone Taqueria/node/31"] is None
    assert bk["Eureka!/node/30"], "its website is one branch page of a locations list"
    assert bk["Wiki Tagged/node/40"], "brand:wikidata alone marks a chain branch"
    assert con.execute("SELECT n_venues FROM brands WHERE brand_key='bareburger'").fetchone()["n_venues"] == 3
    assert V.assign_brand_keys(con, dry_run=True)["venues"] == 0, "idempotent"
    # the same address under "St" and "Saint"; a geocoded twin 12 km away on a namesake street
    assert V._same_addr(V._addr_key("341 St Nicholas Avenue"), V._addr_key("341 Saint Nicholas Avenue")) is True
    con = fresh_db()
    serve([{**el(1, "Maison Harlem", LAT, LON, addr__housenumber="341", addr__street="Saint Nicholas Avenue")}])
    V.ensure_venues(LAT, LON, 1000)
    with con:
        con.execute("INSERT INTO venues (venue_id, name, norm_name, lat, lon, cell, addr, source) VALUES (?,?,?,?,?,?,?,?)",
                    ("geo/abc", "Maison Harlem", "maison harlem", LAT - 0.1, LON + 0.05, store.cell_of(LAT - 0.1, LON + 0.05),
                     "341 St Nicholas Avenue", "osm"))
        store.upsert_deal(con, {"scope": "venue", "venue_id": "geo/abc", "title": "Happy hour $9 drafts", "deal_type": "happy_hour",
                                "trust": "confirmed"}, {"basis": ["special_price"]}, [])
    out = V.merge_duplicate_venues()
    assert out["misplaced"] == 1 and con.execute("SELECT venue_id FROM deals").fetchone()["venue_id"] == "node/1", out
    assert con.execute("SELECT COUNT(*) FROM venues WHERE venue_id='geo/abc'").fetchone()[0] == 0


# ---------------------------------------------------------------- venue layers (atlas/layers.py), fixture files only
FIX = ROOT / "tests" / "atlas" / "fixtures" / "venue_layers"
LBOX = (39.99, -75.01, 40.01, -74.99)


def _layers_db():
    from dealfinder.atlas import layers as L
    con = fresh_db()
    L.CACHE = TMP / f"layers_cache{_n[0]}"

    def fake_get(url, params):
        if params.get("$offset"):
            return []
        name = "sla_active" if url == L.SLA_URL else \
            "dohmh_establishments" if " AS last" in params["$select"] else "dohmh_closures"
        return json.loads((FIX / f"{name}.json").read_text())
    L._get_json = fake_get
    L.overture_file = lambda box: (FIX / "overture.geojsonseq", "2026-10-21.0")
    L.NYC_BOX, L.OPEN_MIN_CONF = LBOX, 0.98           # the fixture box stands in for New York City
    rows = [("node/1", "Blue Heron Tavern", 40.0, -75.0, None), ("node/2", "Corner Slice", 40.001, -75.0, "https://cornerslice.com"),
            ("node/3", "Gamma Grill", 40.002, -75.0, None), ("node/4", "Theta Lounge", 40.005, -74.9995, None),
            ("node/5", "Mu Bar", 40.009, -75.009, None), ("node/6", "Eta Cafe", 40.006, -75.0045, None)]
    with con:
        for vid, name, lat, lon, site in rows:
            con.execute("INSERT INTO venues (venue_id, name, norm_name, amenity, lat, lon, cell, website, source) "
                        "VALUES (?,?,?,?,?,?,?,?,'osm')", (vid, name, name.lower(), "restaurant", lat, lon,
                                                          store.cell_of(lat, lon), site))
        for t in (V.tile_of(40.0, -75.0), V.tile_of(40.0, -75.006)):    # the map's tiles are loaded (a new venue needs that)
            con.execute("INSERT OR REPLACE INTO venue_tiles (tile, status) VALUES (?, 'ok')", (t,))
    return con, L


def _facts(con, vid):
    return {(r["field"], r["layer"]): r["value"] for r in con.execute("SELECT * FROM venue_facts WHERE venue_id=?", (vid,))}


def test_venue_layers_fill_flag_and_reverse():
    """Overture lends a website only where the map has none and only one that carries the name; a confident open
    place the map lacks is added only when a DOHMH record of its name is there; DOHMH flags closures (not when an
    open record of the name is there too) and map venues nothing in the city's list resembles; SLA tags alcohol.
    Every fact has its layer and release, a re-run replaces the last one, and undo puts the map back."""
    con, L = _layers_db()
    out = L.run(LBOX)
    site = lambda vid: con.execute("SELECT website FROM venues WHERE venue_id=?", (vid,)).fetchone()[0]
    assert site("node/1") == "https://blueherontavern.com", out           # not the directory page listed first
    assert site("node/2") == "https://cornerslice.com"                     # the map's own website stays
    assert site("node/3") is None                                          # confidence 0.5 lends nothing
    f1 = _facts(con, "node/1")
    assert f1[("website", "overture")] == "https://blueherontavern.com" and f1[("phone", "overture")] == "2125550199"
    assert con.execute("SELECT release FROM venue_facts WHERE venue_id='node/1' AND field='website'").fetchone()[0] == "2026-10-21.0"
    assert f1[("last_inspected", "dohmh")] == "2026-10-01" and f1[("alcohol", "sla")] == "Restaurant"
    assert ("phone", "dohmh") not in f1                                    # Overture's phone came first
    added = {r[0] for r in con.execute("SELECT venue_id FROM venues WHERE source='overture'")}
    assert added == {"overture/ov-5"}, added    # Zeta: no DOHMH record; Delta: closed; Eta: the map's Eta Cafe
    assert out["overture"]["uncorroborated"] == 1 and _facts(con, "overture/ov-5")[("added", "overture")] == "ov-5"
    assert _facts(con, "node/2")[("possibly_closed", "dohmh")] == "closed_by_dohmh:2026-09-01"
    f3 = _facts(con, "node/3")
    assert ("possibly_closed", "dohmh") not in f3 and f3[("last_inspected", "dohmh")] == "2026-05-01"
    assert f3[("phone", "dohmh")] == "2125550104"
    assert _facts(con, "node/4")[("possibly_closed", "dohmh")] == "not_in_dohmh"
    assert ("possibly_closed", "dohmh") not in _facts(con, "node/5")      # no DOHMH coverage there: not judged
    assert {r["camis"]: r["closed"] for r in L.dohmh_rows()}["105"] is None  # re-opened after its closure
    n = con.execute("SELECT COUNT(*) FROM venue_facts").fetchone()[0]
    assert L.run(LBOX)["after"] == out["after"] and con.execute("SELECT COUNT(*) FROM venue_facts").fetchone()[0] == n
    for layer in L.LAYERS:
        L.undo(con, layer)
    con.commit()
    assert site("node/1") is None and site("node/2") == "https://cornerslice.com"
    assert not con.execute("SELECT 1 FROM venues WHERE source='overture'").fetchone()
    assert not con.execute("SELECT 1 FROM venue_facts").fetchone()


def test_venue_layers_dry_run_and_kept_venue():
    """A dry run writes nothing; undo keeps an added venue that a deal now hangs on."""
    con, L = _layers_db()
    out = L.run(LBOX, dry_run=True)
    assert out["overture"]["added"] == 1 and not con.execute("SELECT 1 FROM venue_facts").fetchone()
    assert con.execute("SELECT website FROM venues WHERE venue_id='node/1'").fetchone()[0] is None
    L.run(LBOX)
    with con:
        store.upsert_deal(con, {"scope": "venue", "venue_id": "overture/ov-5", "title": "Happy hour $5 beers",
                                "deal_type": "happy_hour", "trust": "confirmed"}, {"basis": ["special_price"]}, [])
    assert L.undo(con, "overture")["venues_removed"] == 0
    con.commit()
    assert con.execute("SELECT 1 FROM venues WHERE venue_id='overture/ov-5'").fetchone()
    assert L._site_fits("https://www.joejuice.com/", "Joe & The Juice") and \
        not L._site_fits("http://events.nydailynews.com", "John Mulligan's Fireside Pub")


def test_venue_layers_outside_new_york():
    """Away from New York City the city lists are not fetched and a new venue rests on Overture's confidence alone
    (OPEN_MIN_CONF); none is added in a map tile not loaded yet; generated listing pages are never a website; a run
    over one box leaves another box's layer alone."""
    con, L = _layers_db()
    L.NYC_BOX = (10.0, 10.0, 10.1, 10.1)
    L._get_json = _no_net
    assert L.run(LBOX)["overture"]["added"] == 0                          # 0.95 < OPEN_MIN_CONF
    L.OPEN_MIN_CONF = 0.9
    with con:
        con.execute("UPDATE venue_tiles SET status='failed' WHERE tile=?", (V.tile_of(40.003, -75.002),))
    assert L.run(LBOX)["overture"]["unloaded_tile"] == 2                   # Epsilon's and Zeta's tile
    with con:
        con.execute("UPDATE venue_tiles SET status='ok'")
    out = L.run(LBOX)
    added = {r[0] for r in con.execute("SELECT venue_id FROM venues WHERE source='overture'")}
    assert added == {"overture/ov-5", "overture/ov-6"} and out["overture"]["added_open"] == 2 and "dohmh" not in out, out
    assert not con.execute("SELECT 1 FROM venue_facts WHERE layer IN ('dohmh', 'sla')").fetchone()
    assert not L._own_site("https://blue-heron.hub.biz/") and not L._own_site("https://x.business.site")
    L.undo(con, "overture", (41.0, -75.01, 41.1, -74.99))                 # another box: nothing here goes
    con.commit()
    assert con.execute("SELECT website FROM venues WHERE venue_id='node/1'").fetchone()[0] == "https://blueherontavern.com"
    assert L.undo(con, "overture", LBOX)["venues_removed"] == 2
    con.commit()
    assert not con.execute("SELECT 1 FROM venue_facts").fetchone()
    assert con.execute("SELECT COUNT(*) FROM venues WHERE website IS NOT NULL").fetchone()[0] == 1   # Corner Slice's


def test_a_relay_only_adds_venues_and_fills_blanks():
    """(2026-12-25) A tile laid before: no venue goes, no name, address or website on file changes (also a social page,
    also a venue whose record is gone from the release); a blank website is filled and a new place added."""
    from dealfinder.atlas import layers as L
    con = fresh_db()
    lat, lon = 32.7482, -117.1300
    t = V.tile_of(lat, lon)
    rows = [("node/1", "Blue Heron", lat, lon, None), ("node/2", "Theo's", lat + 0.004, lon, "https://www.facebook.com/theos/"),
            ("overture/a", "Encontro", lat + 0.006, lon, "https://encontro-new.com/"),
            ("overture/b", "Momo Sushi", lat - 0.004, lon, "https://momosushi.com/")]
    with con:
        for vid, name, la, lo, site in rows:
            con.execute("INSERT INTO venues (venue_id, name, norm_name, amenity, lat, lon, cell, website, addr, source) VALUES "
                        "(?,?,?,?,?,?,?,?,'1 Main St',?)", (vid, name, name.lower(), "restaurant", la, lo,
                                                           store.cell_of(la, lo), site, "osm" if "node" in vid else "overture"))
        con.execute("INSERT OR REPLACE INTO venue_tiles (tile, status) VALUES (?, 'ok')", (t,))
        for vid in ("overture/a", "overture/b"):
            L._fact(con, vid, "added", vid[9:], "overture", "2026-11-18.0", vid[9:])
        L._fact(con, "overture/a", "website", "https://encontro-new.com/", "overture", "2026-11-18.0", "a")

    def place(i, name, la, site):
        return {"id": i, "name": name, "lat": la, "lon": lon, "conf": 0.99, "open": True, "cat": "restaurant", "sites": [site],
                "socials": [], "phone": None, "addr": "9 Other St", "brand": None, "dataset": "x"}
    # `a` comes under another name, address and website; `b` is gone from the release
    places = [place("a", "Trattoria Lupo", lat + 0.006, "https://trattorialupo.com/"),
              place("t", "Theo's", lat + 0.004, "https://theos.com/"),
              place("h", "Blue Heron", lat, "https://blueheron.com/"),
              place("n", "Kabob Town", lat - 0.007, "https://kabobtown.com/")]
    table = lambda: {r["venue_id"]: dict(r) for r in con.execute("SELECT * FROM venues")}
    before = table()
    was = (L.overture_food, L.overture_places, L._in_nyc, L.FSQ_AUTO)
    try:
        L.overture_food, L.overture_places = (lambda box: (None, "2026-12-16.0")), (lambda path, box=None: places)
        L._in_nyc, L.FSQ_AUTO = (lambda box: False), False
        L.apply_tile(con, t)
        once = table()
        L.apply_tile(con, t)
    finally:
        L.overture_food, L.overture_places, L._in_nyc, L.FSQ_AUTO = was
    assert set(once) - set(before) == {"overture/n"} and once["node/1"]["website"] == "https://blueheron.com/", once
    before["node/1"]["website"] = "https://blueheron.com/"
    assert {k: once[k] for k in before} == before
    assert table() == once, "a second re-lay changes nothing"


def test_venue_layers_map_gaps():
    """(2026-12-04, recall misses) A record named after its venue plus the neighbourhood lends its website to that
    venue (Oliver's Astoria -> Oliver's); a page on a group's host whose path names the venue is NOT its website
    (taogroup.com/venues/cathedrale-new-york: tried, mostly directories); an own website replaces a Facebook page on
    file, and undo gives the Facebook page back; two names that share only a place name are two businesses (Encontro
    North Park beside North Park Beer Co is added); in New York City a corroborated place with no own website is still
    added, without one, unless it is a company registration or a neighbour already has its website."""
    from dealfinder.atlas import layers as L
    con = fresh_db()
    lat, lon = 32.7482, -117.1300
    rows = [("node/1", "Oliver\u2019s", lat, lon, None), ("node/2", "Cathédral", lat + 0.004, lon, None),
            ("node/3", "Theo's", lat + 0.008, lon, "https://www.facebook.com/theos.fayetteville/"),
            ("node/4", "North Park Beer Co", lat - 0.004, lon + 0.0009, "https://www.northparkbeerco.com/"),
            ("node/5", "El Coyote", lat + 0.00955, lon + 0.003, "https://www.elcoyoteone.com/"),
            ("node/6", "Kabob Town", lat + 0.006, lon - 0.006, None),
            ("node/7", "Momo Sushi Shack", lat + 0.007, lon - 0.007, "momosushishack.com")]
    t = V.tile_of(lat, lon)
    with con:
        for vid, name, la, lo, site in rows:
            con.execute("INSERT INTO venues (venue_id, name, norm_name, amenity, lat, lon, cell, website, source) "
                        "VALUES (?,?,?,?,?,?,?,?,'osm')", (vid, name, name.lower(), "restaurant", la, lo,
                                                          store.cell_of(la, lo), site))
        con.execute("INSERT OR REPLACE INTO venue_tiles (tile, status) VALUES (?, 'ok')", (t,))
        con.execute("INSERT OR REPLACE INTO meta (k, v) VALUES (?, ?)", (f"places:{t}", json.dumps(
            [["North Park", lat, lon, "neighbourhood"], ["Astoria", lat, lon, "neighbourhood"]])))

    def place(i, name, la, lo, sites, conf=0.99):
        return {"id": f"ov-{i}", "name": name, "lat": la, "lon": lo, "conf": conf, "open": True, "cat": "restaurant",
                "sites": sites, "socials": [], "phone": None, "addr": "", "brand": None, "dataset": "meta:CDLA"}
    places = [place(1, "Oliver's Astoria", lat + 0.0001, lon + 0.0001, ["http://OliversAstoria.com/"]),
              place(2, "Cathédrale Restaurant", lat + 0.004, lon + 0.0001, ["https://taogroup.com/venues/cathedrale-new-york/"]),
              place(3, "Theo's", lat + 0.008, lon, ["http://www.theosfayetteville.com/"]),
              place(4, "Encontro North Park", lat - 0.0048, lon + 0.0004, ["http://encontronorthpark.com/"]),
              place(5, "Budda Kitchen & Bar", lat + 0.0012, lon - 0.002, []),
              place(6, "Uncorroborated Grill", lat + 0.0016, lon - 0.002, []),
              place(7, "Other Hotel Bar", lat + 0.002, lon - 0.0025, ["https://www.marriott.com/en-us/hotels/x/dining/"]),
              place(8, "444 Pas Restaurant Associates Llc", lat + 0.0024, lon - 0.003, []),
              place(9, "Mama Rosa", lat + 0.0095, lon + 0.003, ["https://www.elcoyoteone.com/"]),
              place(10, "Pizza Town", lat + 0.0061, lon - 0.006, ["https://pizzatownofnewyork.com/"]),
              place(11, "Momo Sushi Shack", lat + 0.007, lon - 0.007, ["https://order.momosushishack.com/"])]
    box = V.tile_bounds(t)
    city = [{"camis": "9", "name": "BUDDA KITCHEN & BAR", "lat": lat + 0.0012, "lon": lon - 0.0021},
            {"camis": "10", "name": "RESTAURANT ASSOCIATES / CITADEL", "lat": lat + 0.0024, "lon": lon - 0.003},
            {"camis": "11", "name": "MAMA ROSA", "lat": lat + 0.0095, "lon": lon + 0.003}]
    out = L.apply_overture(con, places, "2026-11-18.0", box, city)
    con.commit()
    site = lambda vid: con.execute("SELECT website FROM venues WHERE venue_id=?", (vid,)).fetchone()[0]
    assert site("node/1") == "http://OliversAstoria.com/" and out["matched_twin"] == 1, out
    assert site("node/2") is None, out
    assert site("node/3") == "http://www.theosfayetteville.com/" and out["websites_replaced"] == 1, out
    assert site("node/6") is None, "one shared word is not a twin (Kabob Town / Pizza Town)"
    assert site("node/7") == "momosushishack.com", "a schemeless own site is an own site"
    added = {r[0]: r[1] for r in con.execute("SELECT venue_id, website FROM venues WHERE source='overture'")}
    assert added == {"overture/ov-4": "http://encontronorthpark.com/", "overture/ov-5": None}, (added, out)
    assert out["added_no_site"] == 1 and out["dup_skipped"] == 1, out      # Mama Rosa: its site is El Coyote's
    assert L._site_fits("http://www.cafevendome.com/", "Café Vendôme")
    L.undo(con, "overture")
    con.commit()
    assert site("node/3") == "https://www.facebook.com/theos.fayetteville/" and site("node/1") is None
    assert site("node/4") == "https://www.northparkbeerco.com/"
    assert not con.execute("SELECT 1 FROM venues WHERE source='overture'").fetchone()
    assert not con.execute("SELECT 1 FROM venue_facts").fetchone()
    geo = L.place_words(con, box)
    assert not L._resembles("Encontro North Park", "North Park Beer Co", geo) and \
        L._resembles("Encontro North Park", "North Park Beer Co")
    assert L._resembles("Public House La Jolla", "Public House", geo | {"jolla"})


def test_relay_tiles_offline_dry_run_apply_and_restore():
    """(board #186) relay: the layers over loaded tiles from cached blocks only. A dry run writes nothing; apply
    matches a fresh run; restore of the snapshot puts the tiles back; unloaded tiles, tiles without a cached block and
    a city tile without a cached city pull are skipped, never fetched."""
    con, L = _layers_db()
    L.NYC_BOX, L.OPEN_MIN_CONF = (10.0, 10.0, 10.1, 10.1), 0.9
    L._get_json = _no_net
    L.overture_file = _no_net
    tiles = [V.tile_of(40.0, -75.0), V.tile_of(40.0, -75.006)]
    L.CACHE.mkdir(parents=True, exist_ok=True)
    for t in tiles:
        s, w, n, e = L.region_of(t)
        (L.CACHE / f"overture_food_2026-10-21.0_{s}_{w}_{n}_{e}.geojsonseq").write_text((FIX / "overture.geojsonseq").read_text())
    unloaded, no_block = V.tile_of(40.1, -75.0), V.tile_of(45.0, -75.0)
    with con:
        con.execute("INSERT OR REPLACE INTO venue_tiles (tile, status) VALUES (?, 'ok')", (no_block,))
    dry = L.relay(con, tiles + [unloaded, no_block])
    assert dry["tiles"] == 2 and dry["before"]["overture_venues"] == 0 and dry["after"]["overture_venues"] == 2, dry
    assert dry["after"]["websites"] > dry["before"]["websites"] and dry["after"]["facts_overture"] > 0, dry
    assert dry["skipped"] == {"not_loaded": 1, "no_cached_block": 1}, dry
    assert not con.execute("SELECT 1 FROM venue_facts").fetchone() and \
        not con.execute("SELECT 1 FROM venues WHERE source='overture'").fetchone(), "a dry run writes nothing"
    snap = json.loads(json.dumps(L.snapshot(con, tiles)))          # as the job's log file holds it
    out = L.relay(con, tiles, apply=True)
    assert out["after"] == dry["after"], (out, dry)                          # the dry run showed the real change
    assert con.execute("SELECT COUNT(*) FROM venues WHERE source='overture'").fetchone()[0] == 2
    assert con.execute("SELECT website FROM venues WHERE venue_id='node/1'").fetchone()[0] == "https://blueherontavern.com"
    L.restore(con, snap)
    con.commit()
    assert not con.execute("SELECT 1 FROM venues WHERE source='overture'").fetchone()
    assert con.execute("SELECT website FROM venues WHERE venue_id='node/1'").fetchone()[0] is None
    assert not con.execute("SELECT 1 FROM venue_facts").fetchone()
    L.NYC_BOX = LBOX                                            # a city tile: its pulls are not cached here
    assert L.relay(con, tiles)["skipped"] == {"offline: no cached dohmh_establishments pull": 2}
    assert not getattr(L._offline, "on", False)


_FILL = " ".join(["Fresh food and good company in the neighbourhood since 1998."] * 6)


def _page(title: str, body: str) -> str:
    return f"<html><head><title>{title}</title></head><body><p>{body}</p><p>{_FILL}</p></body></html>"


def _fake_factory(pages: dict, calls: list):
    import contextlib
    from dealfinder.atlas import verify

    @contextlib.asynccontextmanager
    async def factory():
        async def get(url, deadline):
            calls.append(url)
            status, final, html = pages.get(url, (0, url, ""))
            p = verify._P(url, status, html if status == 200 else "", "text/html",
                          None if status == 200 else f"HTTP {status}" if status else "ConnectError")
            p.final_url = final
            return p
        yield get
    return factory


def test_venue_layers_per_tile_and_site_check():
    """A loaded map tile gets the layers once (again only after the tile is refreshed); a failed run (no uvx,
    offline) leaves the tile OSM-only without raising and waits RETRY_S; an Overture website is swept only after one
    GET found it live and the venue's own, a failed check is kept and fetched again after CHECK_RETRY_S."""
    from dealfinder.atlas import discover as D
    con, L = _layers_db()
    L.AUTO = True
    L.overture_food = lambda box: (FIX / "overture.geojsonseq", "2026-10-21.0")
    pages = {"https://blueherontavern.com": (200, "https://blueherontavern.com/", _page(
                 "Blue Heron Tavern", "Happy hour daily 4-7pm. 1 Test St. Reservations: (212) 555-0199")),
             "https://epsilonnoodle.com": (200, "https://epsilonnoodle.com/", _page(
                 "epsilonnoodle.com", "The domain epsilonnoodle.com is for sale! Buy this domain today."))}
    calls: list = []
    L._factory = _fake_factory(pages, calls)
    tiles = [V.tile_of(40.0, -75.0), V.tile_of(40.0, -75.006)]
    out = L.ensure_tiles(tiles)
    assert set(out["applied"]) == set(tiles) and not out["failed"], out
    assert sum(a["overture"]["websites"] for a in out["applied"].values()) == 2, out     # Blue Heron's, Eta's
    assert len(calls) == 3 and out["check"] == {"due": 3, "checked": 3, "ok": 1, "fail": {"parked": 1, "unreached": 1}}
    f1, f5 = _facts(con, "node/1"), _facts(con, "overture/ov-5")
    assert f1[("site_check", "sitecheck")] == "ok" and f5[("site_check", "sitecheck")] == "fail:parked"
    assert con.execute("SELECT release, ref FROM venue_facts WHERE venue_id='node/1' AND field='site_check'").fetchone()[:] \
        == ("https://blueherontavern.com", "200 https://blueherontavern.com/")
    assert ("possibly_closed", "dohmh") in _facts(con, "node/2")          # the city layers ran too (fixture = NYC)
    # what the site reader (discover.read_venue_sites) may read: a website that is not waiting on, or failing, its check
    swept = lambda: {r[0] for r in con.execute(  # noqa: E731
        f"SELECT venue_id FROM venues WHERE website IS NOT NULL AND website != '' AND NOT ({L.UNCHECKED_SQL})")}
    assert "node/1" in swept() and "overture/ov-5" not in swept(), swept()
    # nothing to do the second time: no download, no fetch
    L.overture_food = _no_net
    again = L.ensure_tiles(tiles)
    assert not again["applied"] and not again["failed"] and again["check"]["due"] == 0 and len(calls) == 3
    # the failed check is fetched again after CHECK_RETRY_S, and passes once the site is back
    pages["https://epsilonnoodle.com"] = (200, "https://epsilonnoodle.com/", _page(
        "Epsilon Noodle Bar", "Hand-pulled noodles and a full bar at 5 Test St. Call 212-555-0105"))
    with con:
        con.execute("UPDATE venue_facts SET at='2026-01-01T00:00:00+00:00' WHERE field='site_check'")
    assert L.ensure_tiles(tiles)["check"] == {"due": 2, "checked": 2, "ok": 1, "fail": {"unreached": 1}}
    assert "overture/ov-5" in swept()
    # a refreshed tile runs again; a run that fails leaves the tile as it was, logged, not retried at once
    with con:
        con.execute("UPDATE venue_tiles SET fetched_at='2999-01-01T00:00:00+00:00' WHERE tile=?", (tiles[0],))
    bad = L.ensure_tiles(tiles)
    assert list(bad["failed"]) == [tiles[0]] and "network call" in bad["failed"][tiles[0]], bad
    assert con.execute("SELECT website FROM venues WHERE venue_id='node/1'").fetchone()[0] == "https://blueherontavern.com"
    assert not L.ensure_tiles(tiles)["failed"]                              # inside RETRY_S: not tried again
    L.overture_food = lambda box: (FIX / "overture.geojsonseq", "2026-10-21.0")
    with con:
        con.execute("UPDATE meta SET v=json_set(v, '$.at', '2026-01-01T00:00:00+00:00') WHERE k=?", (f"layers:{tiles[0]}",))
    assert list(L.ensure_tiles(tiles)["applied"]) == [tiles[0]]
    assert _facts(con, "node/1")[("site_check", "sitecheck")] == "ok"      # the check outlives a re-run
    L.AUTO = False
    assert L.ensure_tiles(tiles) == {"applied": {}, "failed": {}, "check": {"due": 0, "checked": 0, "ok": 0, "fail": {}}}


def _undo_before(con, layer, box):
    """layers.undo with a box as it was until 2026-12-21 (each statement read every venue)."""
    inbox = " AND venue_id IN (SELECT venue_id FROM venues WHERE lat BETWEEN ? AND ? AND lon BETWEEN ? AND ?)"
    args = (layer, box[0], box[2], box[1], box[3])
    con.execute("UPDATE venues SET website=(SELECT value FROM venue_facts p WHERE p.venue_id=venues.venue_id AND "
                "p.layer=? AND p.field='website_prev') WHERE venue_id || char(1) || website IN (SELECT venue_id || "
                "char(1) || value FROM venue_facts WHERE layer=? AND field='website'" + inbox + ") AND venue_id IN "
                "(SELECT venue_id FROM venue_facts WHERE layer=? AND field='website_prev')", (layer,) + args + (layer,))
    n_site = con.execute("UPDATE venues SET website=NULL WHERE venue_id || char(1) || website IN (SELECT venue_id || "
                         "char(1) || value FROM venue_facts WHERE layer=? AND field='website'" + inbox + ")", args).rowcount
    n_venue = con.execute("DELETE FROM venues WHERE venue_id IN (SELECT venue_id FROM venue_facts WHERE layer=? AND "
                          "field='added'" + inbox + ") AND venue_id NOT IN (SELECT venue_id FROM deals WHERE venue_id IS "
                          "NOT NULL)", args).rowcount
    con.execute("DELETE FROM venue_facts WHERE layer=? AND NOT (field='added' AND venue_id IN (SELECT venue_id FROM "
                "venues)) AND (" + inbox[5:] + " OR venue_id NOT IN (SELECT venue_id FROM venues))", args)
    return {"websites_removed": n_site, "venues_removed": n_venue}


def test_undo_in_a_box_equals_the_whole_table_statements():
    """(2026-12-21) layers.undo names the box's own venues in every statement: the same rows change as before, on made
    stores with websites changed since, website_prev, venues a deal hangs on, facts of venues that are gone and
    venues on the box's edge."""
    import random
    from dealfinder.atlas import layers as L
    box, seen = (40.0, -100.0, 40.12, -99.88), {"websites_removed": 0, "venues_removed": 0}
    for seed in range(12):
        got = []
        for f in (_undo_before, L.undo):
            rnd, con = random.Random(seed), fresh_db()
            for i in range(120):
                lat, lon = rnd.choice([40.0, 40.12, rnd.uniform(39.9, 40.2)]), rnd.uniform(-100.1, -99.8)
                vid, site = f"node/{i}", rnd.choice([None, "https://a.example", "https://b.example"])
                if rnd.random() < .85:      # else: only its facts are left
                    con.execute("INSERT INTO venues (venue_id, name, lat, lon, cell, website) VALUES (?,?,?,?,?,?)",
                                (vid, f"V{i}", lat, lon, "c", site))
                for field in ("website", "website_prev", "added", "phone"):
                    for layer in ("overture", "sla"):
                        if rnd.random() < .4:
                            con.execute("INSERT INTO venue_facts VALUES (?,?,?,?,'r','x','t')",
                                        (vid, field, rnd.choice(["https://a.example", "https://b.example"]), layer))
                if rnd.random() < .2:
                    con.execute("INSERT INTO deals (deal_id, venue_id, title, scope, status, trust) VALUES (?,?,'t','venue','active','x')",
                                (f"d{i}", vid))
            con.commit()
            r = f(con, "overture", box)
            con.commit()
            got.append((r, *([tuple(x) for x in con.execute(q)] for q in (
                "SELECT * FROM venues ORDER BY venue_id", "SELECT * FROM venue_facts ORDER BY venue_id, field, layer"))))
        assert got[0] == got[1], (seed, got[0][0], got[1][0])
        for k in seen:
            seen[k] += r[k]
    assert min(seen.values()) > 20, seen


def test_overture_download_retries_and_uses_a_file_another_process_finished():
    """2026-11-18: with the local extract a place's tiles load together, and the server and the worker asked the
    Overture CLI for the same block at once: 3 downloads failed and those tiles stayed OSM-only for 6 hours."""
    import importlib.util
    import shutil as _sh
    import subprocess as _sp
    spec = importlib.util.spec_from_file_location("dealfinder.atlas.layers_fresh", ROOT / "dealfinder" / "atlas" / "layers.py")
    L = importlib.util.module_from_spec(spec)          # (other tests replace layers.overture_file for good)
    spec.loader.exec_module(L)
    saved = (_sh.which, _sp.run, L.time.sleep)
    L.CACHE = TMP / "ovt"
    L._release = lambda box: "r1"
    L.stac_index = lambda rel: None          # (2026-12-07) no index: --no-stac (its own test below)
    _sh.which = lambda name: "/usr/bin/" + name
    L.time.sleep = lambda s: None
    box = (1.0, 2.0, 1.12, 2.12)
    calls = []

    def flaky(cmd, **kw):
        calls.append(cmd)
        if len(calls) == 1:
            raise _sp.CalledProcessError(1, cmd, stderr="throttled")
        Path(cmd[cmd.index("-o") + 1]).write_text('{"food_and_drink": 1}\n')
    _sp.run = flaky
    try:
        path, rel = L.overture_file(box)
        assert len(calls) == 2 and path.exists() and rel == "r1", (calls, path, rel)
        path.unlink()
        calls.clear()

        def other_finishes(cmd, **kw):                  # fails, but another process wrote the file meanwhile
            calls.append(cmd)
            L.CACHE.joinpath(f"overture_place_r1_{box[0]}_{box[1]}_{box[2]}_{box[3]}.geojsonseq").write_text("{}\n")
            raise _sp.CalledProcessError(1, cmd, stderr="busy")
        _sp.run = other_finishes
        assert L.overture_file(box)[0].exists() and len(calls) == 1
        # (review of #28) handed a raw file another process deletes once it has cut the block: its cut is used
        food = L.CACHE / f"overture_food_r1_{box[0]}_{box[1]}_{box[2]}_{box[3]}.geojsonseq"

        def raw_gone(b):
            food.write_text('{"food_and_drink": 1}\n')
            return L.CACHE / "deleted-by-the-other-process.geojsonseq", "r1"
        L.overture_file = raw_gone
        assert L.overture_food(box) == (food, "r1") and not list(L.CACHE.glob("*.part"))
    finally:
        _sh.which, _sp.run, L.time.sleep = saved


def _fresh_layers():
    import importlib.util
    spec = importlib.util.spec_from_file_location("dealfinder.atlas.layers_ovt", ROOT / "dealfinder" / "atlas" / "layers.py")
    L = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(L)
    return L


def test_a_fresh_start_has_no_failed_release_lookup_however_short_the_uptime():
    code = "from dealfinder.atlas import layers as L; assert 5.0 - L._release_failed[0] >= 600"     # 5 s after boot
    r = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr[-300:]


def test_overture_block_never_lets_the_cli_ask_stac_and_fetches_the_index_once_per_release():
    """(2026-12-07, board #425) overturemaps 2.1.1 asked stac.overturemaps.org's catalog on every `download -r` and
    the release's index in every new process: two requests per block in a burst, and the catalog answered 429 on the
    first uncached Spokane block. Now the release comes from one catalog request a day and the index from one request
    per release, both through thirdparty.request (our User-Agent, pace, request log); every block runs
    overture_run.py with the cached index (no STAC request from the CLI)."""
    import shutil as _sh
    import subprocess as _sp
    from dealfinder.atlas import thirdparty as TP
    L = _fresh_layers()
    L.CACHE = TMP / "ovt_stac"
    saved = (_sh.which, _sp.run, TP.TRANSPORT, dict(TP.GAP_S))
    sent, cmds = [], []

    def transport(method, url, data, headers, timeout, sink=None):
        sent.append(url)
        if url.endswith("/robots.txt"):
            return 404, {}, b""
        if url == L.STAC_CATALOG_URL:
            return 200, {}, json.dumps({"latest": "2026-11-19.0", "links": []}).encode()
        if url == L.STAC_INDEX_URL.format(release="2026-11-19.0"):
            sink.write(b"PAR1....PAR1")
            return 200, {}, b""
        return 404, {}, b""

    def run(cmd, **kw):
        cmds.append(cmd)
        Path(cmd[cmd.index("-o") + 1]).write_text('{"food_and_drink": 1}\n')
    _sh.which = lambda name: "/usr/bin/" + name
    _sp.run = run
    TP.TRANSPORT = transport
    TP.GAP_S["stac.overturemaps.org"] = 0.0
    TP.GAP_S["overture"] = 0.0
    TP.new_run()
    try:
        boxes = [(1.0, 2.0, 1.12, 2.12), (1.12, 2.0, 1.24, 2.12), (1.24, 2.0, 1.36, 2.12)]
        for b in boxes:
            path, rel = L.overture_file(b)
            assert rel == "2026-11-19.0" and path.exists()
        stac = [u for u in sent if "stac.overturemaps.org" in u and not u.endswith("/robots.txt")]
        assert stac == [L.STAC_CATALOG_URL, L.STAC_INDEX_URL.format(release="2026-11-19.0")], sent   # once each
        assert len(cmds) == 3
        idx = str(L.CACHE / "stac_index_2026-11-19.0.parquet")
        for c in cmds:
            assert c[:5] == ["uvx", "--from", L.OVERTURE_PIN, "python", "-I"] and c[5].endswith("overture_run.py")
            assert c[c.index("--release") + 1] == "2026-11-19.0" and c[c.index("--index") + 1] == idx
            assert "--no-stac" not in c and "releases" not in c and c[c.index("-r") + 1] == "2026-11-19.0"
        # a block already on disk asks nothing
        n = len(sent)
        L.overture_file(boxes[0])
        assert len(sent) == n and len(cmds) == 3
    finally:
        _sh.which, _sp.run, TP.TRANSPORT = saved[:3]
        TP.GAP_S.clear()
        TP.GAP_S.update(saved[3])


def test_overture_stac_429_honours_retry_after_and_blocks_go_no_stac():
    """A 429 from the STAC host (with Retry-After) rests stac.overturemaps.org on the ladder for at least that long
    and asks it nothing more in the run; the release falls back to the last one looked up and the blocks are read
    with --no-stac (the bucket's file footers), one download at a time. The bucket's own rest key is not touched."""
    import shutil as _sh
    import subprocess as _sp
    from dealfinder import livefetch as lf
    from dealfinder.atlas import thirdparty as TP
    L = _fresh_layers()
    L.CACHE = TMP / "ovt_429"
    L.CACHE.mkdir(parents=True, exist_ok=True)
    (L.CACHE / "release_2026-12-01.txt").write_text("2026-11-19.0")      # an earlier day's lookup
    saved = (_sh.which, _sp.run, TP.TRANSPORT, dict(TP.GAP_S))
    sent, cmds = [], []
    week = 7 * 86400

    def transport(method, url, data, headers, timeout, sink=None):
        sent.append(url)
        if url.endswith("/robots.txt"):
            return 404, {}, b""
        return 429, {"Retry-After": str(week)}, b""

    def run(cmd, **kw):
        cmds.append(cmd)
        Path(cmd[cmd.index("-o") + 1]).write_text('{"food_and_drink": 1}\n')
    _sh.which = lambda name: "/usr/bin/" + name
    _sp.run = run
    TP.TRANSPORT = transport
    TP.GAP_S["stac.overturemaps.org"] = 0.0
    TP.GAP_S["overture"] = 0.0
    TP.new_run()
    try:
        path, rel = L.overture_file((5.0, 6.0, 5.12, 6.12))
        assert rel == "2026-11-19.0" and path.exists()
        stac = [u for u in sent if not u.endswith("/robots.txt")]
        assert stac == [L.STAC_CATALOG_URL], sent           # the catalog's 429 stops the host: no index request
        r = lf.resting(L.STAC_CATALOG_URL)
        assert r, "the STAC host rests"
        rest = lf.shared_rests()
        until = max(float((v.get("until") if isinstance(v, dict) else v[0]) or 0) for k, v in rest.items()
                    if "stac.overturemaps.org" in k)
        assert until >= time.time() + week - 120, (until - time.time(), rest)     # Retry-After honoured
        assert not lf.resting(L.OVERTURE_REST_URL), "the bucket is not rested for the STAC host's answer"
        assert cmds and "--no-stac" in cmds[0] and cmds[0][cmds[0].index("--index") + 1] == ""
        L.overture_file((5.12, 6.0, 5.24, 6.12))           # next block: nothing sent to STAC, still --no-stac
        assert [u for u in sent if not u.endswith("/robots.txt")] == stac and "--no-stac" in cmds[1]
    finally:
        _sh.which, _sp.run, TP.TRANSPORT = saved[:3]
        TP.GAP_S.clear()
        TP.GAP_S.update(saved[3])


def test_overture_cut_or_unreadable_index_is_not_kept():
    """(review) a STAC index cut short is not cached; a cached one the CLI cannot read is dropped and the block read
    with --no-stac on the retry."""
    import shutil as _sh
    import subprocess as _sp
    from dealfinder.atlas import thirdparty as TP
    L = _fresh_layers()
    L.CACHE = TMP / "ovt_cut"
    saved = (_sh.which, _sp.run, TP.TRANSPORT, dict(TP.GAP_S))

    def transport(method, url, data, headers, timeout, sink=None):
        if url.endswith("/robots.txt"):
            return 404, {}, b""
        sink.write(b"PAR1 cut short")
        return 200, {}, b""
    TP.TRANSPORT = transport
    TP.GAP_S["stac.overturemaps.org"] = 0.0
    TP.GAP_S["overture"] = 0.0
    TP.new_run()
    cmds = []
    try:
        assert L.stac_index("r9") is None and not list(L.CACHE.glob("stac_index_*"))
        L._release = lambda box: "r9"
        bad = L.CACHE / "stac_index_r9.parquet"
        bad.write_bytes(b"PAR1....PAR1")
        L.stac_index = lambda rel: bad if bad.exists() else None

        def run(cmd, **kw):
            cmds.append(cmd)
            if "--no-stac" not in cmd:
                raise _sp.CalledProcessError(3, cmd, stderr="overture_run: index unreadable: ArrowInvalid")
            Path(cmd[cmd.index("-o") + 1]).write_text("{}\n")
        _sh.which = lambda name: "/usr/bin/" + name
        _sp.run = run
        L.time.sleep = lambda s: None
        path, _ = L.overture_file((3.0, 3.0, 3.12, 3.12))
        assert path.exists() and len(cmds) == 2 and "--no-stac" in cmds[1] and not bad.exists(), cmds
    finally:
        _sh.which, _sp.run, TP.TRANSPORT = saved[:3]
        TP.GAP_S.clear()
        TP.GAP_S.update(saved[3])


def test_overture_downloads_one_at_a_time():
    """Two threads (or processes: the lock is an flock) asking for two blocks: the second CLI run starts only after
    the first ended."""
    import shutil as _sh
    import subprocess as _sp
    from dealfinder.atlas import thirdparty as TP
    L = _fresh_layers()
    L.CACHE = TMP / "ovt_one"
    L._release = lambda box: "r1"
    L.stac_index = lambda rel: None
    saved = (_sh.which, _sp.run, dict(TP.GAP_S))
    spans, lock = [], threading.Lock()

    def run(cmd, **kw):
        t0 = time.monotonic()
        time.sleep(0.3)
        Path(cmd[cmd.index("-o") + 1]).write_text("{}\n")
        with lock:
            spans.append((t0, time.monotonic()))
    _sh.which = lambda name: "/usr/bin/" + name
    _sp.run = run
    TP.GAP_S["overture"] = 0.0
    try:
        ts = [threading.Thread(target=L.overture_file, args=((9.0 + i * 0.12, 9.0, 9.12 + i * 0.12, 9.12),))
              for i in range(2)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        (a0, a1), (b0, b1) = sorted(spans)
        assert b0 >= a1, spans
    finally:
        _sh.which, _sp.run = saved[:2]
        TP.GAP_S.clear()
        TP.GAP_S.update(saved[2])


def test_overture_run_helper_never_asks_stac():
    """overture_run.py replaces the CLI's STAC fetchers and its release check (read here: the CLI is not installed in
    the app's environment)."""
    src = (ROOT / "dealfinder" / "atlas" / "overture_run.py").read_text()
    for needle in ("core._get_stac_catalog = no_stac", "core._download_stac_index = no_stac",
                   "cli.get_available_releases = core.get_available_releases", "core._cached_stac_indexes[release]"):
        assert needle in src, needle
    import ast
    ast.parse(src)


def test_tile_load_runs_layers_after_callers_are_released():
    """The tile fetcher lays the venue layers over the tiles it stored, after the callers waiting on them are let go
    (the first answer never waits for Overture); not when the load failed."""
    from dealfinder.atlas import layers as L
    fresh_db()
    store.connect()
    seen, evs = [], [threading.Event()]
    old_fetch, old_ensure = V._fetch_elements, L.ensure_tiles
    L.ensure_tiles = lambda tiles, *a, **k: seen.append((list(tiles), [e.is_set() for e in evs]))
    try:
        V._fetch_elements = lambda tiles, *a, **k: []
        V._fetcher(["1333_-2500"], evs, {})
        assert seen == [(["1333_-2500"], [True])], seen
        V._fetch_elements = _no_net
        V._fetcher(["1333_-2501"], [threading.Event()], {})
        assert len(seen) == 1
    finally:
        V._fetch_elements, L.ensure_tiles = old_fetch, old_ensure


def test_site_check_verdicts():
    """page_verdict: live and the venue's own, or why not."""
    from dealfinder.atlas import layers as L, verify

    def p(status, html, final="https://bluefin.com/", error=None):
        x = verify._P("https://bluefin.com", status, html, "text/html", error)
        x.final_url = final
        return x
    v = {"name": "Bluefin Sushi", "addr": "120 Main Street", "phone": "5205550142",
         "places": {"names": ["tucson", "dunbar spring"], "zips": ["85705"]}}
    url = "https://bluefin.com"
    assert L.page_verdict(p(200, _page("Bluefin Sushi | Tucson", "Sushi and sake. Order online.")), url, v) == "ok"
    assert L.page_verdict(p(200, _page("Home", "Welcome to Bluefin Sushi, 120 Main St.")), url, v) == "ok"
    assert L.page_verdict(p(200, _page("Slot Gacor Maxwin", "Bluefin Sushi situs slot gacor, judi togel casino")),
                          url, v) == "fail:spam"
    assert L.page_verdict(p(200, _page("Bluefin 金刚王者信用", "Bluefin Limited 儿童游乐设备厂家 " * 20)), url, v) == \
        "fail:spam", "a name in the title and the address is not enough (Jovi's, Buffalo)"
    assert L.page_verdict(p(200, _page("Home", "Bluefin Sushi has closed its doors. Thank you, Tucson.")), url, v) == \
        "fail:closed"
    assert L.page_verdict(p(200, _page("Acme Plumbing", "Pipes, drains and water heaters since 1971.")), url, v) == \
        "fail:not_venue"
    assert L.page_verdict(p(200, _page("Bluefin Sushi", "Sushi bar"), final="https://bigsushigroup.com/"), url, v) == \
        "fail:moved"
    assert L.page_verdict(p(200, _page("Bluefin Sushi", "Sushi bar, call 520-555-0142"),
                            final="https://bigsushigroup.com/bluefin"), url, v) == "ok"
    assert L.page_verdict(p(200, _page("Bluefin", "menu"), final="https://www.yelp.com/biz/bluefin"), url, v) == \
        "fail:excluded_host"
    # (local precision, 2026-11-20) a misspelt map name ("Ponchana" for Pochana) on a page that prints the venue's own
    # street, written the Queens way ("33-16 30th avenue"): its own site; the same page for another street is not
    po = {"name": "Ponchana", "addr": "33-16 30th Avenue", "places": {"names": ["astoria"], "zips": ["11103"]}}
    pochana = _page("Pochana Thai Kitchen | Astoria, NYC", "Pochana 33-16 30th Avenue Astoria, NY 11103. Authentic Thai cooking.")
    assert L.page_verdict(p(200, pochana, final="https://www.pochananyc.com/"), "http://pochananyc.com/", po) == "ok"
    assert L.page_verdict(p(200, pochana, final="https://www.pochananyc.com/"), "http://pochananyc.com/",
                          dict(po, addr="12 Other Street")) == "fail:not_venue"
    # an ordinal printed without its suffix ("190 n 14 st" for "190 N 14th St": KRU Brooklyn)
    assert L._street_or_phone({"addr": "190 N 14th St"}, "location 190 n 14 st, brooklyn, ny 11249")
    # (review of #41) a name the page does not print, and no street: the phone alone is not enough (a Woodside Korean
    # restaurant whose map phone is a bakery chain's branch's), it is beside a near spelling of the name
    bakery = _page("Rainbow Bakery", "Locations: 39-61 61st Street, Woodside, NY 11377 718-555-0121. Fresh cakes daily.")
    fs = {"name": "Foodside", "addr": "69-74 61st Street", "phone": "7185550121", "places": {"names": ["woodside"]}}
    assert L.page_verdict(p(200, bakery, final="https://rainbowbakeryny.com"), "https://rainbowbakeryny.com", fs) == \
        "fail:not_venue"
    inat = _page("Order Online Direct", "Inatteso Pizzabar. Call 212-555-0120 for reservations. Lunch and dinner.")
    assert L.page_verdict(p(200, inat, final="https://www.inatteso.com/"), "http://www.inatteso.com/",
                          {"name": "Inatesso", "addr": "", "phone": "2125550120", "places": {}}) == "ok"
    # (review of #41) not another place on a same-named street, nor a time range
    from dealfinder.atlas import venues as VV
    for addr, page, want in (("200 E 14th St", "200 w 14th st", False), ("200 E 14th St", "200 east 14th street", True),
                             ("100 5th Ave", "100 5th street, brooklyn", False), ("100 5th Ave", "100 fifth avenue", True),
                             ("12 3rd Ave", "open 12 to 3 pm daily", False), ("33-16 30th Avenue", "33 30th st", False),
                             ("400 North Water Street", "400 south water st", False), ("123 Main St", "125 main st", False),
                             ("113 Saint Marks Place", "113 st. marks pl", True), ("100 Avenue A", "100 avenue b", False)):
        assert VV.street_on_page(addr, page) is want, (addr, page)
    # another country's domain for a venue in the US (Overture's pizzaemporium.com.au on a Brooklyn venue)
    assert L.foreign_site("https://www.pizzaemporium.com.au/", {"lat": 40.597, "lon": -73.95})
    assert not L.foreign_site("https://www.alibabas.ca/", {"lat": 43.655, "lon": -79.387}), "a Toronto venue's .ca"
    wix = "<html><head><title>HOME | Bluefin</title></head><body>" + "<style>.a{x:1}</style>" * 3 + _FILL + "</body></html>"
    # title + name-fit host, script-only page: its own, unless the same site is on a venue in another metro (a
    # chain's site, a namesake lent twice); then something on it must say where (2026-11-18, review of #20)
    assert L.page_verdict(p(200, wix), url, v) == "ok"
    assert L.page_verdict(p(200, wix), url, dict(v, far_twin=True)) == "fail:elsewhere"
    # ... or the page puts it in another region: only out-of-area ZIPs, or only out-of-area phone numbers
    pho = _page("Pho Van | Vietnamese Restaurant | 11651 SW Beaverton Hillsdale Hwy, Beaverton, OR 97005", "Pho.")
    assert L.page_verdict(p(200, pho.replace("Pho Van", "Bluefin Sushi")), url, v) == "fail:elsewhere"
    wa = _page("Bluefin Sushi", "Bellingham: 505 32nd St., Bellingham, WA (360) 555-0120. Renton: (425) 555-0120")
    assert L.page_verdict(p(200, wa), url, dict(v, places=dict(v["places"], codes=["520"]))) == "fail:elsewhere"
    assert L.page_verdict(p(200, wa.replace("(425)", "(520)")), url, dict(v, places=dict(v["places"], codes=["520"]))) \
        == "ok"                                                     # one branch in the area code: a local chain
    ld = '<script type="application/ld+json">{"address": {"addressLocality": "Tucson", "postalCode": "85705"}}</script>'
    assert L.page_verdict(p(200, wix.replace("</head>", ld + "</head>")), url, v) == "ok"
    assert L.page_verdict(p(200, _page("Pokeworks", "Poke bowls in Tucson"), final="https://pokeworks.com/"),
                          "https://pokeworks.com", {"name": "Pokéworks", "places": v["places"]}) == "ok"
    assert L.page_verdict(p(403, "", error="HTTP 403"), url, v) == "fail:blocked"
    assert L.page_verdict(p(0, "", error="disallowed by robots.txt"), url, v) == "fail:blocked"
    assert L.page_verdict(p(0, "", error="robots.txt unreachable (ConnectError)"), url, v) == "fail:unreached"
    assert L.page_verdict(p(429, "", error="HTTP 429"), url, v) == "fail:busy"
    assert L.page_verdict(p(0, "", error="ConnectError"), url, v) == "fail:unreached"
    assert L.page_verdict(p(404, "", error="HTTP 404"), url, v) == "fail:dead"
    assert L.page_verdict(p(200, "<html><body><div id=root></div></body></html>"), url, v) == "fail:empty"
    # review of #13: a name printed with its "the"; the name only in og:site_name (a logo); a slow robots.txt is
    # tried again soon; a short "coming soon" page; a redirect to a name-fit host that is no place to eat or drink
    rocks = {"name": "Yogurt On The Rocks", "addr": "1886 Garnet Ave"}
    assert L.page_verdict(p(200, _page("Home", "Yogurt on the Rocks, 1886 Garnet Ave, San Diego"),
                            final="https://yogurtontherocks.com/"), "https://yogurtontherocks.com", rocks) == "ok"
    logo = _page("HOME", "Menus Order Locations Catering Our story. Tucson, AZ").replace(
        "</head>", "<meta property=\"og:site_name\" content=\"BLUEFIN SUSHI\"></head>")
    assert L.page_verdict(p(200, logo), url, v) == "ok"
    assert L.page_verdict(p(0, "", error="robots.txt unreachable (ReadTimeout)"), url, v) == "fail:busy"
    soon = "<html><head><title>Bluefin</title></head><body><p>BLUEFIN'S COMING SOON. Subscribe for news.</p>" \
           "<p>" + "Sign up to keep up to date with our upcoming ventures. " * 4 + "</p></body></html>"
    assert L.page_verdict(p(200, soon), url, v) == "fail:parked"
    # (2026-12-06) the registrar's parking stub (the whole page is one script sending the browser to /lander) is a
    # parked address, not a script-rendered site; a page with anything else of its own is judged as before
    stub = '<!DOCTYPE html><html><head><script>window.onload=function(){window.location.href="/lander"}</script></head></html>'
    assert L.lander_stub(stub) and L.page_verdict(p(200, stub), url, v) == "fail:parked"
    assert L.page_verdict(p(200, stub.replace('/lander"', '/lander?utm_campaign=search&utm_source=bing"')), url, v) == "fail:parked"
    assert L.page_verdict(p(200, stub + '<script type="module" src="https://static.example/beacon.min.js"></script>'),
                          url, v) == "fail:parked"
    assert L.lander_stub(stub.replace("<!DOCTYPE html>", "")) and L.lander_stub("\n " + stub.upper().replace("/LANDER", "/lander") + "\n")
    for not_stub in (stub.replace("/lander", "/landing"), stub.replace("/lander", "/lander-menu"),
                     stub.replace("/lander", "https://other.example/lander"),
                     stub.replace("</head>", "</head><body><div id=root></div></body>"),
                     stub.replace("<head>", "<head><title>Bluefin</title>"), stub + "x" * 1000,
                     "<html><body><div id=root></div><script>window.location.href=\"/lander\"</script></body></html>",
                     # (review) anything of the site's own after the stub, however short; an inline script after it;
                     # a page that merely contains the stub; attributes that say it is another template; a query
                     # longer than a campaign tag; the redirect without the onload wrapper
                     stub + "<body><h1>Bluefin</h1><p>Happy hour 4-7, $5 drafts</p></body>", stub + "Bluefin",
                     stub + "<script>go()</script>", "<div>Bluefin</div>" + stub,
                     stub.replace("<html>", '<html lang="en">'), stub.replace("<script>", '<script type="module">'),
                     stub.replace('/lander"', "/lander?" + "q" * 301 + '"'),
                     stub.replace("window.onload=function(){", "").replace('"}', '"')):
        assert not L.lander_stub(not_stub), not_stub[:80]
        assert L.page_verdict(p(200, not_stub), url, v) != "fail:parked", not_stub[:80]
    t0 = time.monotonic()                    # the length test comes first: a huge look-alike is answered at once
    assert not L.lander_stub(stub.replace('"}', '"' + " " * 200_000 + "x"))
    assert time.monotonic() - t0 < 0.5
    assert L.page_verdict(p(200, _page("Bluefin Holdings", "Pipes, valves and industrial supply since 1971."),
                            final="https://bluefinholdings.com/"), url, v) == "fail:moved"


def test_site_check_needs_location_agreement():
    """2026-11-17: Overture lent hongkongharvard.com (a Cambridge MA restaurant) to six "Hong Kong" venues in New York
    and San Diego; the check passed them on the name in the title plus "reads like a restaurant". A page found by name
    is the venue's own only when it agrees on where: the venue's street or phone, its city or neighbourhood, a ZIP
    code of its area, or a phone in its area code (structured data and the site's host count)."""
    from dealfinder.atlas import layers as L, verify

    def p(html, final="https://www.hongkongharvard.com/"):
        x = verify._P(final, 200, html, "text/html")
        x.final_url = final
        return x
    hk = _page("Hong Kong Restaurant | Harvard Square", "Chinese food and scorpion bowls since 1954. 1238 Massachusetts "
               "Ave, Cambridge, MA 02138. Call (617) 555-0121 for takeout.")
    url = "http://www.hongkongharvard.com"
    brooklyn = {"name": "Hong Kong Cafe", "addr": "", "phone": "7185550122",
                "places": {"names": ["bedford-stuyvesant", "brooklyn", "new york", "nyc"], "zips": ["11205", "11216"]}}
    hillcrest = {"name": "Hong Kong Restaurant", "addr": "3871 Fourth Ave", "phone": "6195550122",
                 "places": {"names": ["hillcrest", "san diego"], "zips": ["92103"]}}
    cambridge = {"name": "Hong Kong", "addr": "1238 Massachusetts Avenue, Cambridge", "phone": None,
                 "places": {"names": ["cambridge", "harvard square"], "zips": ["02138"]}}
    assert L.page_verdict(p(hk), url, brooklyn) == "fail:elsewhere"
    assert L.page_verdict(p(hk), url, hillcrest) == "fail:elsewhere"
    assert L.page_verdict(p(hk), url, cambridge) == "ok"                  # its street (and city) on the page
    assert L.page_verdict(p(hk), url, dict(cambridge, addr="", places={"names": [], "zips": ["02138"]})) == "ok"
    assert L.page_verdict(p(hk), url, dict(cambridge, addr="", places={}, phone="6175550120")) == "ok"   # area code
    # the host names the place (mathildebrooklyn.com) though the page does not
    m = _page("Mathilde", "French bistro. Reservations and menus.")
    assert L.page_verdict(p(m, "https://www.mathildebrooklyn.com/"), "https://www.mathildebrooklyn.com",
                          dict(brooklyn, name="Mathilde")) == "ok"
    assert L.page_verdict(p(m, "https://www.mathilde.com/"), "https://www.mathilde.com",
                          dict(brooklyn, name="Mathilde", far_twin=True)) == "fail:elsewhere"
    # place_terms: offline names and ZIPs from the venue's own address, nearby addresses and the map's place nodes
    fresh_db()
    con = store.connect()
    con.executemany("INSERT INTO venues (venue_id, name, norm_name, lat, lon, cell, addr, source) VALUES (?,?,?,?,?,?,?,'osm')",
                    [("n1", "A", "a", 40.6872, -73.9567, store.cell_of(40.6872, -73.9567), "1 Fulton St, Brooklyn, NY 11216"),
                     ("n2", "B", "b", 40.6880, -73.9570, store.cell_of(40.6880, -73.9570), "9 Gates Ave")])
    con.commit()
    t = L.place_terms(40.6871959, -73.9567201, "")
    assert {"brooklyn", "new york", "nyc"} <= set(t["names"]) and t["zips"] == ["11216"], t
    assert "cambridge" in L.place_terms(42.37, -71.12, "1238 Massachusetts Avenue, Cambridge")["names"]


def test_claimed_website_is_checked_before_it_is_read():
    """(2026-11-18) A website attached by name alone (the guide pass's venue_website, an own-looking page at ingest)
    goes through the same location check as an Overture one before the sweep or the guide pass reads it."""
    from dealfinder.atlas import discover as D
    con, L = _layers_db()
    with con:
        con.execute("UPDATE venues SET name='Hong Kong Cafe', addr='1 Test St, Brooklyn, NY 11216' WHERE venue_id='node/3'")
        assert L.claim_website(con, "node/3", "https://www.hongkongharvard.com", "cell:x:drinks")
        assert not L.claim_website(con, "node/2", "https://other.example", "cell:x:drinks")    # has one: kept
    unchecked = lambda: {r[0] for r in con.execute(f"SELECT venue_id FROM venues WHERE {L.UNCHECKED_SQL}")}  # noqa: E731
    swept = lambda: {r[0] for r in con.execute(  # noqa: E731 - what discover.read_venue_sites may read
        f"SELECT venue_id FROM venues WHERE website IS NOT NULL AND website != '' AND NOT ({L.UNCHECKED_SQL})")}
    assert "node/3" in unchecked() and "node/3" not in swept()
    pages = {"https://www.hongkongharvard.com": (200, "https://www.hongkongharvard.com/", _page(
        "Hong Kong Restaurant | Harvard Square", "Chinese food since 1954. 1238 Massachusetts Ave, Cambridge, MA 02138."))}
    L._factory = _fake_factory(pages, [])
    out = L.check_sites(con, (40.0019, -75.0001, 40.0021, -74.9999), time.monotonic() + 10)
    assert out["fail"] == {"elsewhere": 1}, out
    assert "node/3" in unchecked() and "node/3" not in swept()
    pages["https://www.hongkongharvard.com"] = (200, "https://www.hongkongharvard.com/", _page(
        "Hong Kong Cafe", "Dim sum in Brooklyn. 1 Test St."))
    with con:
        con.execute("UPDATE venue_facts SET at='2026-01-01T00:00:00+00:00' WHERE field='site_check'")
    assert L.check_sites(con, (40.0019, -75.0001, 40.0021, -74.9999), time.monotonic() + 10)["ok"] == 1
    assert "node/3" not in unchecked() and "node/3" in swept()
    # a multi-city site (the same domain on a venue 400 km away) whose home page names no place: its contact page
    # gives the street, so it is this venue's own
    with con:
        con.execute("INSERT INTO venues (venue_id, name, norm_name, amenity, lat, lon, cell, website, source) VALUES "
                    "('node/99','Hong Kong Cafe','hong kong cafe','restaurant',43.0,-75.0,?,?,'osm')",
                    (store.cell_of(43.0, -75.0), "https://www.hongkongharvard.com"))
        con.execute("DELETE FROM venue_facts WHERE field='site_check'")        # (an 'ok' is never re-checked)
    pages["https://www.hongkongharvard.com"] = (200, "https://www.hongkongharvard.com/", _page(
        "Hong Kong Cafe", "Dim sum. <a href='/contact-us'>Contact</a>"))
    assert L.check_sites(con, (40.0019, -75.0001, 40.0021, -74.9999), time.monotonic() + 10)["fail"] == {"elsewhere": 1}
    pages["https://www.hongkongharvard.com/contact-us"] = (200, "https://www.hongkongharvard.com/contact-us", _page(
        "Contact", "Find us at 1 Test St."))
    with con:
        con.execute("UPDATE venue_facts SET at='2026-01-01T00:00:00+00:00' WHERE field='site_check'")
    assert L.check_sites(con, (40.0019, -75.0001, 40.0021, -74.9999), time.monotonic() + 10)["ok"] == 1


def test_round12_place_lookup_retries_biases_rejects_and_keeps_dense_centroids():
    """Round 12 edge battery, place= (Nominatim answers recorded 2026-11-17, trimmed; no network):
    a transient failure is retried once ("Chelsea", "Staten Island", "07030" failed once then worked; "LaGuardia
    Airport", "JFK", "Paris, TX" failed behind a busy throttle); a geocoder that stays down is GeocodeUnavailable, not
    "no such place"; "Central Park" is Manhattan's (a bounded search around the caller or the market finds what the
    world's top ten leave out), never Chicago's or a Virginia mall's; "123 Fake Street" is not a shop in Xi'an; and
    "Union Square" stays on its centroid, which is already among the venues (it was snapped 900 m into the East
    Village)."""
    V.GEOCODE_RETRY_S = 0.0
    fresh_db()
    tries = []

    def flaky(path, q):
        tries.append(q)
        if len(tries) == 1:
            return TimeoutError("busy")
        return [_place("Chelsea District", 40.7465, -74.0015, 0.52, kind="neighbourhood", city="New York")]
    nominatim(flaky)
    g = V.geocode_place("Chelsea")
    assert g is not None and g["label"].startswith("Chelsea") and round(g["lat"], 3) == 40.746 and len(tries) == 2
    fresh_db()
    nominatim(lambda path, q: TimeoutError("down"))
    try:
        V.geocode_place("LaGuardia Airport")
        raise AssertionError("a geocoder that does not answer is not 'no such place'")
    except V.GeocodeUnavailable:
        pass
    # Central Park: the world's results (recorded) have no New York reading; the bounded search around the bias does
    world = [_place("Central Park", 56.1089, -3.3471, 0.45, kind="leisure", cc="gb", state="GB-SCT", city="Cowdenbeath"),
             _place("Central Park", 41.8540, -87.7149, 0.28, kind="railway", state="US-IL", city="Chicago"),
             _place("Central Park", 38.3025, -77.5096, 0.27, kind="retail", state="US-VA", city="Fredericksburg")]
    nyc = _place("Central Park", 40.7826, -73.9656, 0.62, kind="park", city="New York")
    nyc["category"] = "leisure"

    def central(path, q):
        return [nyc] if q.get("bounded") else world
    for near in (None, (40.7359, -73.9911)):
        fresh_db()
        nominatim(central)
        g = V.geocode_place("Central Park", near=near)
        assert round(g["lat"], 2) == 40.78 and "New York" in g["label"], (near, g)
        assert sum(1 for c in CALLS["nominatim"] if c[1].get("bounded")) == 1, "one bounded search, no more"
    fresh_db()
    xian = {"lat": "34.2635467", "lon": "108.9379486", "importance": 7.04e-05, "addresstype": "shop", "name": "Fake Market Street",
            "category": "shop", "display_name": "Fake Market Street, Lianhu District, Xi'an", "address": {"country_code": "cn"}}
    nominatim(lambda path, q: [xian])
    assert V.geocode_place("123 Fake Street") is None, "another continent at near-zero importance is no reading"
    # Union Square: 20 venues around its centroid; the denser cluster of its box (the East Village) must not win
    con = fresh_db()
    nominatim(lambda path, q: [_place("Union Square", 40.7361, -73.9902, 0.53, kind="neighbourhood", city="New York",
                                      box=(40.7261, 40.7461, -74.0002, -73.9802))])
    with con:
        for i in range(20):
            con.execute(V._INSERT, [f"node/5{i}", f"Spot {i}", f"spot {i}", None, "restaurant", None, 40.7355 + (i % 5) * 2e-4,
                                    -73.9905 + (i % 4) * 2e-4, "c", None, None, "", "osm", store.now_iso()])
        for i in range(40):
            con.execute(V._INSERT, [f"node/6{i}", f"EV {i}", f"ev {i}", None, "bar", None, 40.7281 + (i % 5) * 1e-4,
                                    -73.9870 + (i % 8) * 1e-4, "c", None, None, "", "osm", store.now_iso()])
    g = V.geocode_place("Union Square", load_s=0)
    assert (g["lat"], g["lon"], g["snapped"]) == (40.7361, -73.9902, False), g
    V.GEOCODE_RETRY_S = 1.2


def test_missing_extract_is_reported_and_never_held_on():
    """(review of PR #37) A fresh checkout has no data/cache/osm_extract.sqlite: the ask must not wait 20 s on
    Overpass. extract_status says why; extract_covers_point is False, so search._coverage sets no map wait."""
    assert V.extract_status("0") == "off"
    assert V.extract_status(str(TMP / "nope.sqlite")).startswith("missing: ")
    old = V.EXTRACT
    try:
        V.EXTRACT = str(TMP / "nope.sqlite")
        assert V.extract_covers_point(35.2784, -93.1338) is False
    finally:
        V.EXTRACT = old


def test_review57_a_mirror_or_geocoder_that_refuses_is_not_asked_again_at_once():
    # (review of #57) a 429 / 403 from an Overpass mirror came back fast and was retried up to 6 times within seconds
    # (the main instance asks for a 30 s pause after a 429), and a Nominatim 403 / 429 was retried after 1.2 s
    import urllib.error
    fresh_db()
    V.HEDGE_S = 0.0

    def fake(mirror, query, timeout):
        CALLS["overpass"].append((mirror, query))
        raise RuntimeError("HTTP 429")
    V._overpass_request = fake
    try:
        V._fetch_elements([V.tile_of(LAT, LON)], hard_s=3.0)
        raise AssertionError("every mirror refused: the fetch must fail")
    except RuntimeError:
        pass
    per = {}
    for m, _q in CALLS["overpass"]:
        per[m] = per.get(m, 0) + 1
    assert per and max(per.values()) == 1, per

    def refuse(path, params, max_wait_s=1.0):
        CALLS["nominatim"].append(path)
        raise urllib.error.HTTPError("https://nominatim.test/search", 403, "Forbidden", {}, None)
    V._nominatim = refuse
    try:
        V._nominatim_retry("search", {"q": "x"}, 1.0)
    except urllib.error.HTTPError:
        pass
    assert CALLS["nominatim"] == ["search"], CALLS["nominatim"]


def _town_extract(path: str, days_old: int = 2) -> None:
    rows = [(e["type"], e["id"], e.get("lat", (e.get("center") or {}).get("lat")),
             e.get("lon", (e.get("center") or {}).get("lon")), e["tags"]) for e in TOWN]
    box = [(LON - 0.2, LAT - 0.2), (LON + 0.2, LAT - 0.2), (LON + 0.2, LAT + 0.2), (LON - 0.2, LAT + 0.2), (LON - 0.2, LAT - 0.2)]
    cut = (datetime.now(timezone.utc) - timedelta(days=days_old)).isoformat(timespec="seconds")
    V.write_extract(path, rows, [box], source="test.osm.pbf", osm_date=cut.replace("+00:00", "Z"))


def test_review64_ask_time_map_comes_from_the_local_extract_only():
    """(review of #64) Ask-time discovery is gone, but a point whose map was never loaded still gets it at ask time,
    from the local extract only (venues.ensure_local): never Overpass, never the venue layers, no thread; a tile
    already loaded is left as it is until due its 60-day refresh (then, since 2026-11-27, reloaded from the extract),
    one outside the extract is left as it is; ATLAS_ASK_MAP=0 (ASK_MAP)
    turns it off; a stale extract is not used."""
    from dealfinder.atlas import layers
    con = fresh_db()
    path = str(TMP / "extract_ask.sqlite")
    _town_extract(path)
    V.EXTRACT = path
    real_layers, real_fetch = layers.ensure_tiles, V._fetch_elements
    layers.ensure_tiles = lambda *a, **k: _no_net()
    V._fetch_elements = lambda *a, **k: _no_net()
    threads0 = threading.active_count()
    try:
        r = V.ensure_local(LAT, LON, 1000)
        assert r["loaded"] == 6 and r["tiles"] == 1 and r["skipped"] == 0 and "error" not in r, r
        assert threading.active_count() == threads0 and not CALLS["overpass"]
        assert {x["status"] for x in con.execute("SELECT status FROM venue_tiles")} == {"ok"}
        assert con.execute("SELECT COUNT(*) FROM venues").fetchone()[0] == 6
        assert con.execute("SELECT brand_key FROM venues WHERE venue_id='node/1'").fetchone()[0] == "subway"
        # a later ask: one indexed read, nothing loaded
        assert V.ensure_local(LAT, LON, 1000)["tiles"] == 0
        # (2026-11-27) a loaded tile due its refresh reloads from the extract (newer data), store-only, no thread
        con.execute("UPDATE venue_tiles SET fetched_at='2020-01-01T00:00:00+00:00'")
        con.commit()
        assert V.ensure_local(LAT, LON, 1000)["tiles"] == 1 and not CALLS["overpass"]
        assert con.execute("SELECT fetched_at FROM venue_tiles").fetchone()[0] > "2020-01-02"
        assert threading.active_count() == threads0
        # a tile outside the extract: nothing, no network
        out = V.ensure_local(LAT + 0.3, LON, 500)
        assert out["tiles"] == 0 and "error" not in out, out
        # a 'failed' tile (an earlier Overpass failure) inside the extract is loaded
        con = fresh_db()
        V.EXTRACT = path
        con.execute("INSERT INTO venue_tiles (tile, fetched_at, n, status, error) VALUES (?,?,0,'failed','HTTP 504')",
                    (V.tile_of(LAT, LON), store.now_iso()))
        con.commit()
        assert V.ensure_local(LAT, LON, 1000)["loaded"] == 6
        # off switch, and a stale extract (60+ days): nothing
        con = fresh_db()
        V.EXTRACT = path
        V.ASK_MAP = False
        try:
            assert V.ensure_local(LAT, LON, 1000)["tiles"] == 0
        finally:
            V.ASK_MAP = True
        _town_extract(path, days_old=61)
        assert V.ensure_local(LAT, LON, 1000)["tiles"] == 0
        assert con.execute("SELECT COUNT(*) FROM venues").fetchone()[0] == 0
        # tiles another thread is loading are skipped, never waited on
        _town_extract(path)
        ev = threading.Event()
        V._inflight[V.tile_of(LAT, LON)] = ev
        try:
            out = V.ensure_local(LAT, LON, 1000)
            assert out["tiles"] == 0 and out["skipped"] == 1, out
        finally:
            V._inflight.pop(V.tile_of(LAT, LON), None)
        # the budget: no group starts once it has passed
        assert V.ensure_local(LAT, LON, 1000, budget_s=-1)["tiles"] == 0
        assert V.ensure_local(LAT, LON, 1000)["tiles"] == 1 and not V._inflight
    finally:
        layers.ensure_tiles, V._fetch_elements = real_layers, real_fetch


def test_review64_a_never_mapped_point_answers_chain_offers_at_its_branches():
    """(review of #64) The removed ask path loaded a new point's map from the local extract, so a consumer in a city
    nobody onboarded still got the chain offers at the branches around them. search() does that load first (no
    network), so the answer has the branch's chain offer and says the area's local spots have not been checked."""
    from dealfinder.atlas import search as S
    con = fresh_db()
    path = str(TMP / "extract_ask2.sqlite")
    _town_extract(path)
    V.EXTRACT = path
    real_fetch = V._fetch_elements
    V._fetch_elements = lambda *a, **k: _no_net()
    now = store.now_iso()
    con.execute("INSERT OR REPLACE INTO chain_offer (offer_id, brand_key, title, terms, price, items, dishes, windows, "
                "dayparts, offer_kind, deal_type, gates, audience, participating, sources, checked_at, confidence, "
                "status, first_seen, categories, tags) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                ("t-sub-1", "subway", "$6.99 footlong", "$6.99 footlong", 6.99,
                 json.dumps([{"name": "footlong", "price": 6.99}]), "[]",
                 json.dumps([{"days": None, "start_time": None, "end_time": None}]), json.dumps(["lunch", "dinner"]),
                 "price_point", "bundle", "[]", "[]", 0,
                 json.dumps([{"url": "https://www.subway.example/deals", "kind": "brand_site", "quote": "$6.99 footlong",
                              "page_confirmed": 1, "checked_at": now}]),
                 now, "high", "active", now, json.dumps(["food"]), json.dumps({"basis": ["bundle_price"]})))
    con.commit()
    try:
        S.GRAPH_TTL_S = 0
        V.ASK_MAP = False                                 # the store only: nothing on the map, nothing to answer
        r0 = S.search(LAT, LON, intent="lunch")
        assert not r0["deals"] and not r0.get("chains") and r0["coverage"]["venues"] == 0, r0
        V.ASK_MAP = True
        # (review of #84) asked at local noon today: a lunch ask made after lunch (this file run at 22:00 in Des Moines)
        # lists the offer under another day, and the test failed on main by the clock
        from zoneinfo import ZoneInfo
        noon = datetime.now(ZoneInfo(V.tz_of(LAT, LON))).strftime("%Y-%m-%dT12:00:00")
        r = S.search(LAT, LON, when=noon, intent="lunch", _now=noon)
        rows = r["deals"] + (r.get("chains") or [])
        assert any(d.get("chain") and "6.99" in (d.get("title") or "") for d in rows), r
        assert r["coverage"]["venues"] >= 5 and r["coverage"]["pending"] == 0, r["coverage"]
        assert r["coverage"]["status"] == "partial" and S.UNREAD_MARK in r["coverage"]["note"], r["coverage"]
        assert "search" not in r["say"].lower(), r["say"]
        # a plain look at the area: the chain-only lead says the local spots were not checked
        r2 = S.search(LAT, LON)
        assert r2["say"].startswith(S.UNREAD_LEAD) and "Subway" in r2["say"], r2["say"]
        assert not CALLS["overpass"]
    finally:
        V.ASK_MAP = True
        V._fetch_elements = real_fetch


if __name__ == "__main__":
    tests = [(k, f) for k, f in list(globals().items()) if k.startswith("test_") and callable(f)]
    only = sys.argv[1:]
    failed = 0
    for name, fn in tests:
        if only and not any(o in name for o in only):
            continue
        t0 = time.time()
        try:
            fn()
            print(f"ok   {name} ({time.time() - t0:.2f}s)")
        except AssertionError as e:
            failed += 1
            import traceback
            traceback.print_exc()
            print(f"FAIL {name}: {e}")
    print(f"{len(tests) - failed}/{len(tests)} passed" if not only else f"failed: {failed}")
    sys.exit(1 if failed else 0)
