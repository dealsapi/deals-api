"""Offline tests for the monthly OSM extract (dealfinder/atlas/osm_extract.py) and map tiles that refresh from the
local extract instead of Overpass (venues._fetcher, ensure_local, reload_from_extract; docs/DECISIONS.md 2026-11-27
"Monthly OSM extract").

No network: every socket connect and host lookup raises, thirdparty.TRANSPORT is a mock, Overpass (_fetch_elements)
raises if called. Small extracts are written here (never the machine's local OSM extract), the clock is fixed
(venues._now), and each test has its own temporary DB.

    .venv/bin/python tests/atlas/test_osm_extract.py
"""
import _nomodel  # noqa: F401  (review of #81) first: no test reaches a model (tests/atlas/_nomodel.py)
import hashlib
import json
import os
import socket
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TMP = Path(tempfile.mkdtemp(prefix="atlas_osm_extract_"))
os.environ["DEALFINDER_ATLAS_DB"] = str(TMP / "atlas0.db")
os.environ["ATLAS_REST_FILE"] = str(TMP / "rests.json")
os.environ["ATLAS_THIRD_PARTY_DB"] = str(TMP / "third_party.db")
os.environ["ATLAS_OSM_EXTRACT"] = str(TMP / "extract.sqlite")
os.environ["ATLAS_DATA_DIR"] = str(TMP / "data")
os.environ["ATLAS_VENUE_LAYERS"] = "0"
os.environ.pop("ATLAS_OVERPASS", None)
os.environ.pop("ATLAS_CONTACT", None)
os.environ.pop("DEALFINDER_PUBLIC", None)
sys.path.insert(0, str(ROOT))


def _no_net(*a, **k):
    raise AssertionError("a real network call in a unit test")


socket.socket.connect = socket.socket.connect_ex = socket.create_connection = socket.getaddrinfo = _no_net

from dealfinder.atlas import layers, osm_extract as OX, store, thirdparty as tp, venues as V  # noqa: E402

layers.ensure_tiles = lambda tiles, **k: {}                 # no Overture download in a test
# (review of #85) the download record's path no longer follows ATLAS_DATA_DIR (it is the shared data folder's):
# never the machine's own record in a test
OX.STATE = TMP / "data" / "osm" / "download-state.json"
assert str(Path.home()) not in str(OX.STATE) or str(TMP) in str(OX.STATE)
NOW = datetime(2030, 1, 20, 12, tzinfo=timezone.utc).timestamp()
V._now = lambda: NOW                                        # never today's date
OVERPASS_CALLS = []


def _overpass(tiles, *a, **k):
    OVERPASS_CALLS.append(list(tiles))
    raise AssertionError("Overpass asked")


V._fetch_elements = _overpass
assert V.OVERPASS is False, "Overpass is off unless the owner sets ATLAS_OVERPASS=1"
BOX = [[(-118.0, 32.0), (-116.0, 32.0), (-116.0, 34.0), (-118.0, 34.0)]]   # (lon, lat) rings: the extract's boundary
T = V.tile_of(32.72, -117.17)
S, W, N, E = V.tile_bounds(T)
IN = lambda f: (S + (N - S) * f, W + (E - W) * f)          # noqa: E731 - a point inside tile T


def extract(rows, osm_date="2030-01-15T21:00:00Z", path=None):
    path = path or os.environ["ATLAS_OSM_EXTRACT"]
    V.write_extract(path, rows, BOX, source="us-300115.osm.pbf", osm_date=osm_date)
    return path


_n = [0]


def fresh_db():
    _n[0] += 1
    store.DB = TMP / f"atlas{_n[0]}.db"
    return store.connect()


def venue(con, vid, name, lat, lon, source="osm", website=None, amenity=None, addr=None):
    con.execute("INSERT INTO venues (venue_id, name, norm_name, lat, lon, cell, source, website, fetched_at, amenity, "
                "addr) VALUES (?,?,?,?,?,?,?,?,?,?,?)", (vid, name, name.lower(), lat, lon, store.cell_of(lat, lon),
                                                         source, website, "2029-12-01T00:00:00+00:00", amenity, addr))


def deal(con, did, vid, status="active"):
    con.execute("INSERT INTO deals (deal_id, scope, venue_id, title, status, trust) VALUES (?,?,?,?,?,'reported')",
                (did, "venue", vid, "Happy hour $5 drafts", status))


def tile_row(con, tile, fetched_at, status="ok", n=4):
    con.execute("INSERT OR REPLACE INTO venue_tiles (tile, fetched_at, n, status) VALUES (?,?,?,?)",
                (tile, fetched_at, n, status))


def seed_old_tile(con):
    """Tile T loaded 2029-11-01 (80 days before NOW: due) with five venues: one kept, one gone without deals, one gone
    with an active deal, an October-seed 'geo/' venue and a relation the extract cannot hold."""
    la, lo = IN(0.5)
    venue(con, "node/1", "Harbor Tap", la, lo, website="https://harbortap.example/")
    venue(con, "node/2", "Closed Cafe", la + 0.001, lo)
    venue(con, "node/3", "Gone Grill", la + 0.002, lo)
    deal(con, "d3", "node/3")
    venue(con, "geo/abc123", "Seed Bistro", la + 0.003, lo)
    deal(con, "dg", "geo/abc123")
    venue(con, "geo/def456", "Seed Diner", la + 0.0035, lo)                  # no deal: still never "gone"
    venue(con, "relation/9", "Food Hall", la + 0.004, lo)
    tile_row(con, T, "2029-11-01T00:00:00+00:00", n=6)
    con.commit()
    la, lo = IN(0.5)
    return [("node", 1, la, lo, {"amenity": "bar", "name": "Harbor Tap"}),
            ("node", 4, la + 0.005, lo, {"amenity": "pub", "name": "New Pub"}),
            ("node", 5, la + 0.006, lo, {"amenity": "cafe", "name": "Second Cafe"}),
            ("node", 6, la + 0.007, lo, {"amenity": "bar", "name": "Third Bar"})]


def test_a_due_tile_reloads_from_the_extract_never_overpass_and_holds_venues_with_deals():
    con = fresh_db()
    extract(seed_old_tile(con))
    assert V.reload_due(con.execute("SELECT * FROM venue_tiles WHERE tile=?", (T,)).fetchone(), V._extract_date())
    r = V.ensure_venues(*IN(0.5), 100, timeout_s=10)
    assert not OVERPASS_CALLS and not r["failed"], r
    t = con.execute("SELECT * FROM venue_tiles WHERE tile=?", (T,)).fetchone()
    assert t["status"] == "ok" and t["fetched_at"].startswith("2030-01-15T21:00"), dict(t)   # dated by the extract
    ids = {x[0] for x in con.execute("SELECT venue_id FROM venues")}
    assert {"node/1", "node/4", "node/5", "node/6"} <= ids
    assert "node/2" not in ids, "gone from the map and no deal: deleted"
    assert {"node/3", "geo/abc123", "geo/def456", "relation/9"} <= ids, ids
    assert con.execute("SELECT website FROM venues WHERE venue_id='node/1'").fetchone()[0] == "https://harbortap.example/"
    assert con.execute("SELECT status FROM deals WHERE deal_id='d3'").fetchone()[0] == "active", "never retired"
    held = V.map_gone(con)
    assert [h["venue_id"] for h in held] == ["node/3"], held
    assert held[0]["deals_active"] == 1 and held[0]["data_at"].startswith("2030-01-15"), held


def _reload_then_relay(con, rows, places):
    """Tile T from the map file, then Overture's `places` over it again."""
    extract(rows)
    V.reload_from_extract([T], due_only=False)
    was = (layers.overture_food, layers.overture_places, layers._in_nyc, layers.FSQ_AUTO)
    try:
        layers.overture_food, layers.overture_places = (lambda box: (None, "2030-01-10.0")), (lambda path, box=None: places)
        layers._in_nyc, layers.FSQ_AUTO = (lambda box: False), False
        layers.apply_tile(con, T)
    finally:
        layers.overture_food, layers.overture_places, layers._in_nyc, layers.FSQ_AUTO = was
    return {r["venue_id"]: dict(r) for r in con.execute("SELECT * FROM venues")}


def test_a_lent_website_outlives_a_reload_that_gives_a_social_page():
    """(2026-12-25) ours from Overture stays over the map's social page, the one it replaced or a new one; an own site
    the map gives wins, and so does its page over a site that is not from a layer."""
    con = fresh_db()
    la, lo = IN(0.5)
    fb = "https://www.facebook.com/x/"
    for i, name in enumerate(("Harbor Tap", "Blue Heron", "Corner Slice", "Old Mill"), 1):
        venue(con, f"node/{i}", name, la + i * 0.001, lo, website=f"https://own{i}.example/")
        if i < 4:
            layers._fact(con, f"node/{i}", "website", f"https://own{i}.example/", "overture", "r", "x")
    layers._fact(con, "node/1", "website_prev", fb, "overture", "r", "x")
    tile_row(con, T, "2029-11-01T00:00:00+00:00")
    con.commit()
    tag = lambda n, w: {"amenity": "bar", "name": n, "website": w}
    got = _reload_then_relay(con, [("node", 1, la + 0.001, lo, tag("Harbor Tap", fb)),
                                   ("node", 2, la + 0.002, lo, tag("Blue Heron", "https://www.instagram.com/heron")),
                                   ("node", 3, la + 0.003, lo, tag("Corner Slice", "https://cornerslice.example/")),
                                   ("node", 4, la + 0.004, lo, tag("Old Mill", fb))], [])
    assert [got[f"node/{i}"]["website"] for i in (1, 2, 3, 4)] == ["https://own1.example/", "https://own2.example/",
                                                                  "https://cornerslice.example/", fb], got


def test_a_place_new_on_the_map_that_a_layer_gave_us_stays_one_venue():
    """(2026-12-25) the map's element of a venue we hold from a layer is not a second venue: ours keeps its row and takes
    the hours and website it lacks; a namesake further off, and a second one beside it, are places of their own. Stable on a
    second reload."""
    con = fresh_db()
    la, lo = IN(0.5)
    venue(con, "fsq/a", "Jardin Corona", la, lo, source="fsq", website="https://jardincorona.example/")
    venue(con, "overture/b", "Taqueria Coyutla", la - 0.004, lo, source="overture")
    deal(con, "da", "fsq/a")
    tile_row(con, T, "2029-11-01T00:00:00+00:00", n=1)
    con.commit()
    before = dict(con.execute("SELECT * FROM venues WHERE venue_id='fsq/a'").fetchone())
    tag = {"amenity": "restaurant", "name": "Jardin Corona"}
    rows = [("node", 1, la + 0.0001, lo, {**tag, "opening_hours": "Mo-Su 11:00-21:00",
                                                  "website": "https://other.example/"}),
            ("node", 2, la + 0.0002, lo, tag), ("node", 3, la + 0.004, lo, tag),
            ("node", 4, la - 0.0041, lo, {"amenity": "restaurant", "name": "Coyutla",
                                                  "website": "https://coyutla.example/"})]
    for _ in range(2):
        got = _reload_then_relay(con, rows, [])
        assert set(got) == {"fsq/a", "overture/b", "node/2", "node/3"}, sorted(got)
        assert got["fsq/a"] == {**before, "opening_hours": "Mo-Su 11:00-21:00"}, got["fsq/a"]
        assert got["overture/b"]["website"] == "https://coyutla.example/", got["overture/b"]
        assert not con.execute("SELECT 1 FROM venue_map_gone").fetchone()


def test_a_blank_website_takes_no_social_page_and_no_refused_site_from_the_map():
    """(2026-12-25, review of #562) a social page would keep Overture's own site out later; a refused site was taken
    back from this venue (undo_venue)."""
    con = fresh_db()
    la, lo = IN(0.5)
    names = {"overture/a": ("Harbor Tap", "https://www.facebook.com/harbor"), "overture/b": ("Blue Heron", "https://gone.example/x"),
             "overture/c": ("Corner Slice", "https://slice.example/")}
    for i, (vid, (name, _)) in enumerate(names.items()):
        venue(con, vid, name, la + i * 0.002, lo, source="overture")
    con.execute("INSERT INTO venue_facts VALUES ('overture/b','website_refused',?,'repair','r','x','t')",
                (layers.refused_key("https://gone.example/x"),))
    tile_row(con, T, "2029-11-01T00:00:00+00:00", n=1)
    con.commit()
    got = _reload_then_relay(con, [("node", i + 1, la + i * 0.002, lo, {"amenity": "bar", "name": n, "website": w})
                                   for i, (n, w) in enumerate(names.values())], [])
    assert {k: v["website"] for k, v in got.items()} == {"overture/a": None, "overture/b": None,
                                                         "overture/c": "https://slice.example/"}, got


def test_a_held_venue_back_on_the_map_is_no_longer_reported():
    con = fresh_db()
    rows = seed_old_tile(con)
    extract(rows)
    V.reload_from_extract([T], due_only=False)
    assert [h["venue_id"] for h in V.map_gone(con)] == ["node/3"]
    la, lo = IN(0.5)
    extract(rows + [("node", 3, la + 0.002, lo, {"amenity": "restaurant", "name": "Gone Grill"})],
            osm_date="2030-01-16T21:00:00Z")
    r = V.reload_from_extract([T], due_only=False)
    assert r["tiles"] == 1 and V.map_gone(con) == [], (r, V.map_gone(con))


def test_a_venue_moved_into_the_next_tile_of_the_same_load_keeps_its_website():
    con = fresh_db()
    t2 = V.tile_of(N + 0.01, (W + E) / 2)
    la, lo = IN(0.5)
    venue(con, "node/7", "Mover", la, lo, website="https://mover.example/")
    tile_row(con, T, "2029-12-01T00:00:00+00:00", n=1)
    tile_row(con, t2, "2029-12-01T00:00:00+00:00", n=0)
    con.commit()
    extract([("node", 7, N + 0.01, (W + E) / 2, {"amenity": "bar", "name": "Mover"})])
    V.reload_from_extract([T, t2], due_only=False)
    r = con.execute("SELECT lat, website FROM venues WHERE venue_id='node/7'").fetchone()
    assert r and r["lat"] > N and r["website"] == "https://mover.example/", r and dict(r)


def test_a_tile_not_due_or_with_data_as_new_as_the_extract_is_left_alone():
    con = fresh_db()
    rows = seed_old_tile(con)
    extract(rows)
    tile_row(con, T, "2030-01-10T00:00:00+00:00")                            # 10 days old: not due
    con.commit()
    assert V.reload_from_extract([T])["skipped_not_due"] == 1
    tile_row(con, T, "2030-01-15T21:00:00+00:00")
    con.commit()
    V._now = lambda: NOW + 70 * 86400                                       # due, but the extract is no newer (and stale)
    try:
        assert not V.reload_due(con.execute("SELECT * FROM venue_tiles WHERE tile=?", (T,)).fetchone(),
                                "2030-01-15T21:00:00+00:00")
    finally:
        V._now = lambda: NOW


def test_a_stale_tile_reloads_once_past_its_backoff():
    con = fresh_db()
    extract(seed_old_tile(con))
    tile_row(con, T, datetime.fromtimestamp(NOW - 7 * 3600, timezone.utc).isoformat(), status="stale")
    con.commit()
    assert V.reload_due(con.execute("SELECT * FROM venue_tiles WHERE tile=?", (T,)).fetchone(), V._extract_date())


def test_an_ask_reloads_a_due_tile_from_the_extract():
    con = fresh_db()
    extract(seed_old_tile(con))
    r = V.ensure_local(*IN(0.5), 100, budget_s=5)
    assert r["tiles"] >= 1 and "error" not in r, r
    assert con.execute("SELECT fetched_at FROM venue_tiles WHERE tile=?", (T,)).fetchone()[0].startswith("2030-01-15")
    assert not OVERPASS_CALLS


def test_a_tile_outside_the_extract_stays_unloaded_with_overpass_off():
    con = fresh_db()
    extract([])
    far = (40.75, -73.98)                                                    # not inside BOX
    r = V.ensure_venues(*far, 100, timeout_s=10)
    assert r["failed"] and not OVERPASS_CALLS, r
    row = con.execute("SELECT status, error FROM venue_tiles WHERE tile=?", (V.tile_of(*far),)).fetchone()
    assert row["status"] == "failed" and "Overpass off" in row["error"], dict(row)


def test_an_out_of_date_extract_reloads_nothing_and_the_old_tile_keeps_serving():
    con = fresh_db()
    extract(seed_old_tile(con), osm_date="2029-11-01T00:00:00Z")            # 80 days old at NOW: unusable
    assert V.extract_status().startswith("stale")
    r = V.ensure_venues(*IN(0.5), 100, timeout_s=10)
    assert not OVERPASS_CALLS
    row = con.execute("SELECT status FROM venue_tiles WHERE tile=?", (T,)).fetchone()
    assert row["status"] == "stale" and con.execute("SELECT COUNT(*) FROM venues").fetchone()[0] == 6, (r, dict(row))


# ------------------------------------------------------------------------------------- osm_extract (the job)
def two_extracts(drop: int):
    rows = [("node", i, *IN(0.1 + i / 400), {"amenity": "restaurant", "name": f"R{i}"}) for i in range(1, 101)]
    old = extract(rows, "2030-01-01T21:00:00Z", str(TMP / "old.sqlite"))
    new = extract(rows[drop:] + [("node", 999, *IN(0.9), {"place": "suburb", "name": "Hood"})],
                  "2030-01-15T21:00:00Z", str(TMP / "new.sqlite"))
    return old, new


def test_compare_passes_within_the_tolerance_and_fails_past_it():
    old, new = two_extracts(3)
    c = OX.compare(old, new, [("Testville", [T])], 5.0)
    assert c["ok"] and c["areas"][0]["old"] == 100 and c["areas"][0]["new"] == 97 and c["areas"][0]["removed"] == 3, c
    old, new = two_extracts(6)
    c = OX.compare(old, new, [("Testville", [T])], 5.0)
    assert not c["ok"] and "Testville" in c["why"][0], c
    c = OX.compare(new, old, [("Testville", [T])], 50.0)
    assert not c["ok"] and any("older" in w for w in c["why"]), "new data older than the current extract"


def test_switch_keeps_the_plain_file_for_rollback_and_rollback_restores_it():
    old, new = two_extracts(0)
    d = TMP / "sw"
    (d / "cache").mkdir(parents=True)
    link = str(d / "cache" / "osm_extract.sqlite")
    Path(link).write_bytes(Path(old).read_bytes())                          # the plain file before the first switch
    st = d / "extracts"
    r = OX.switch(link, new, st)
    assert os.path.islink(link) and os.path.realpath(link) == os.path.realpath(new), r
    prev = r["previous"]
    assert prev.endswith("osm_extract-300115.sqlite") and os.path.exists(prev), r
    assert V._extract_meta(link)["osm_date"] == "2030-01-15T21:00:00Z", "the server reads through the link"
    r = OX.rollback(link, st)
    assert os.path.realpath(link) == os.path.realpath(prev), r


def test_prune_keeps_current_previous_and_the_newest_pbf():
    st, od = TMP / "pr" / "extracts", TMP / "pr"
    st.mkdir(parents=True)
    for n in ("osm_extract-300101.sqlite", "osm_extract-300115.sqlite", "osm_extract-300201.sqlite"):
        (st / n).write_text("x")
    (st / "current").write_text(str(st / "osm_extract-300201.sqlite"))
    (st / "previous").write_text(str(st / "osm_extract-300115.sqlite"))
    for n in ("us-300101.osm.pbf", "us-300201.osm.pbf", "us-300301.osm.pbf.part"):
        (od / n).write_text("x")
    gone = OX.prune(st, od)
    assert sorted(Path(g).name for g in gone) == ["osm_extract-300101.sqlite", "us-300101.osm.pbf"], gone
    assert (od / "us-300301.osm.pbf.part").exists()


# ---- (2026-12-15) the OSM planet from osm-pds (AWS Open Data), cut locally: a mock bucket, never the network ------
PDS = tp.OSM_PDS_HOST
BODY = bytes(range(256)) * 400
BODY_MD5 = hashlib.md5(BODY).hexdigest()                                      # noqa: S324
NAME = "planet-300114.osm.pbf"                                                # the newest with its .md5 on 2030-01-20
US = "us-300114.osm.pbf"
WHEN = datetime(2030, 1, 20, 12, tzinfo=timezone.utc)
LISTED = {"2030": ["2030/planet-300107.osm.pbf", "2030/planet-300107.osm.pbf.md5", "2030/" + NAME,
                   "2030/" + NAME + ".md5", "2030/" + NAME + ".torrent", "2030/planet-300121.osm.pbf",
                   "2030/planet-300121.osm.pbf.md5",                        # dated after "now": never chosen
                   "2030/planet-300118.osm.pbf"],                           # no .md5 beside it: never chosen
          "2029": ["2029/planet-291231.osm.pbf", "2029/planet-291231.osm.pbf.md5"]}


def _listing(prefix: str) -> bytes:
    year = prefix.split("/")[0]
    keys = "".join(f"<Contents><Key>{k}</Key><Size>1</Size></Contents>" for k in LISTED.get(year, [])
                   if k.startswith(prefix))
    return (f'<?xml version="1.0" encoding="UTF-8"?><ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
            f"<Name>osm-pds</Name><Prefix>{prefix}</Prefix>{keys}</ListBucketResult>").encode()


class Bucket:
    """A mock osm-pds: records every request, counts connections open at once, lists LISTED, serves NAME and its
    .md5 (Range honoured), answers robots.txt with 404 (as the real bucket did on 2026-12-15), and can answer one kind
    of request with a refusal or break the transfer part way."""

    def __init__(self, refuse=None, cut_at=None, md5_404=False):
        self.sent, self.open, self.most_open, self.refuse, self.cut_at, self.md5_404 = [], 0, 0, refuse, cut_at, md5_404

    def __call__(self, method, url, data, headers, timeout, sink=None):
        self.sent.append((method, url, dict(headers)))
        self.open += 1
        self.most_open = max(self.most_open, self.open)
        try:
            if url.endswith("/robots.txt"):
                return 404, {}, b""
            if "list-type=2" in url:
                kind = "list"
            else:
                kind = "md5" if url.endswith(".md5") else ("head" if method == "HEAD" else "get")
            if self.refuse and self.refuse[0] == kind:
                r = self.refuse[1]
                if isinstance(r, BaseException):
                    raise r
                return r, {}, b""
            if kind == "list":
                from urllib.parse import parse_qs, urlparse
                return 200, {}, _listing(parse_qs(urlparse(url).query)["prefix"][0])
            if kind == "md5":
                if self.md5_404 or NAME not in url:
                    return 404, {}, b""
                return 200, {}, f"{BODY_MD5}  {NAME}\n".encode()
            if kind == "head":
                return 200, {"Content-Length": str(len(BODY)), "Accept-Ranges": "bytes"}, b""
            start = int(headers.get("Range", "bytes=0-")[6:-1])
            if self.cut_at is not None and start < self.cut_at:
                sink.write(BODY[start:self.cut_at])
                self.cut_at = None
                raise ConnectionResetError("connection reset by peer")
            sink.write(BODY[start:])
            return (206 if start else 200), {}, b""
        finally:
            self.open -= 1


CUTS = []


def _fake_cut(planet, poly, out):
    """osmium-tool stubbed: the "US" is the planet's first half (no binary needed in a unit test)."""
    CUTS.append((planet, poly, out))
    data = Path(planet).read_bytes()
    Path(out).write_bytes(data[: len(data) // 2])
    return {"file": out, "bytes": len(data) // 2, "cut_s": 0.0}


OX.cut = _fake_cut


def geo_fresh(server, sub):
    """Own data dir (OSM_DIR, the download state), rest file and request log; a new run of this process."""
    base = TMP / sub
    od = base / "osm"
    od.mkdir(parents=True)
    OX.OSM_DIR, OX.STATE = od, od / "download-state.json"
    os.environ["ATLAS_REST_FILE"] = str(base / "rests.json")
    os.environ["ATLAS_THIRD_PARTY_DB"] = str(base / "third_party.db")
    from dealfinder import livefetch as lf
    lf._REST.clear()
    lf._LADDER.clear()
    tp.TRANSPORT, tp.GAP_S[PDS] = server, 0.0
    tp.new_run()
    return od


def geo_run(**kw):
    """One run of the job, its build stubbed to fail (exit 4 means: downloaded, verified and cut, then the build)."""
    real = OX.build
    OX.build = lambda pbf, poly, out: (_ for _ in ()).throw(RuntimeError("build not part of this test"))
    try:
        return OX.run(force=True, do_switch=False, link=str(TMP / "none.sqlite"), areas_db=str(TMP / "none.db"),
                      out_dir=OX.OSM_DIR / "extracts", **kw)
    finally:
        OX.build = real


def _with_now(fn, when=WHEN):
    """Run fn with the module's clock at `when` (choose_dated, claim_attempt read the real clock otherwise)."""
    real_dt, real_time = OX.datetime, OX.time.time

    class _DT(datetime):
        @classmethod
        def now(cls, tz=None):
            return when if tz else when.replace(tzinfo=None)

        @classmethod
        def strptime(cls, *a):
            return datetime.strptime(*a)
    OX.datetime, OX.time.time = _DT, (lambda: when.timestamp())
    try:
        return fn()
    finally:
        OX.datetime, OX.time.time = real_dt, real_time


def test_the_source_is_osm_pds_over_https_robots_honoured_and_geofabrik_obeyed():
    assert OX.BASE == "https://osm-pds.s3.amazonaws.com" and PDS == "osm-pds.s3.amazonaws.com"
    assert tp.ROBOTS[PDS] == "honour" and tp.ROBOTS["download.geofabrik.de"] == "honour"
    assert tp.POLICY[PDS] == {"osm-extract"}
    assert OX.planet_key(NAME) == "2030/" + NAME and OX.us_name(NAME) == US
    assert Path(OX.POLY).exists() and Path(OX.POLY).read_text().rstrip().endswith("END"), "the US boundary is committed"
    src = (ROOT / "dealfinder" / "atlas" / "osm_extract.py").read_text()
    assert "geofabrik.de/north" not in src.lower() and "boto" not in src
    # never an AWS profile or key: the job's shell clears them, the template points the AWS files at /dev/null
    sh = (ROOT / "ops" / "atlas-osm-extract.sh").read_text()
    assert "unset AWS_PROFILE" in sh and "AWS_ACCESS_KEY_ID" in sh and "AWS_SHARED_CREDENTIALS_FILE=/dev/null" in sh
    assert not (ROOT / "ops" / "com.dealsapi.atlas.osm-extract.plist").exists(), "the Geofabrik template is retired"


def test_one_attempt_lists_once_downloads_on_one_connection_cuts_and_deletes_the_planet():
    srv = Bucket()
    od = geo_fresh(srv, "pds_ok")
    os.environ.pop("ATLAS_CONTACT", None)
    os.environ["AWS_ACCESS_KEY_ID"], os.environ["AWS_PROFILE"] = "AKIAEXAMPLE", "other-business"
    try:
        rc = _with_now(geo_run)
    finally:
        os.environ.pop("AWS_ACCESS_KEY_ID")
        os.environ.pop("AWS_PROFILE")
    assert rc == 4, rc                                                       # the (stubbed) build fails after the cut
    kinds = [(m, u.split("amazonaws.com", 1)[1]) for m, u, _ in srv.sent]
    assert kinds == [("GET", "/robots.txt"), ("GET", "/?list-type=2&prefix=2030/planet-"),
                     ("GET", f"/2030/{NAME}.md5"), ("HEAD", f"/2030/{NAME}"), ("GET", f"/2030/{NAME}")], kinds
    assert srv.most_open == 1, "one connection at a time"
    assert all(h["User-Agent"] == tp.APP_UA for _, _, h in srv.sent)
    assert not any(k.lower() in ("authorization", "x-amz-security-token") for _, _, h in srv.sent for k in h), \
        "anonymous: never a signed request, whatever AWS variables the machine has"
    assert not (od / NAME).exists() and not (od / (NAME + ".md5")).exists(), "the planet is deleted after the cut"
    assert (od / US).read_bytes() == BODY[: len(BODY) // 2]
    assert (od / (US + ".md5")).read_text().split()[0] == hashlib.md5((od / US).read_bytes()).hexdigest()  # noqa: S324
    assert CUTS[-1][1] == OX.POLY
    st = json.loads(OX.STATE.read_text())
    assert st["file"] == US and len(st["attempts"]) == 1 and st["success"], st


def test_the_newest_listed_planet_with_its_md5_and_last_year_in_january():
    srv = Bucket()
    geo_fresh(srv, "pds_list")
    assert _with_now(lambda: OX.list_planets()) == [NAME, "planet-300107.osm.pbf"]
    jan2 = datetime(2030, 1, 2, 12, tzinfo=timezone.utc)                     # nothing dated 2030 is out yet
    srv = Bucket()
    geo_fresh(srv, "pds_list_jan")                                           # (the clock goes back: a fresh pace file)
    assert _with_now(lambda: OX.list_planets(jan2), jan2) == ["planet-291231.osm.pbf"]
    assert [u.rsplit("=", 1)[1] for _, u, _ in srv.sent if "list-type" in u] == ["2030/planet-", "2029/planet-"]


def test_a_crash_loop_makes_one_attempt_a_day_and_a_success_blocks_6_days():
    srv = Bucket(cut_at=5000)                                               # the transfer breaks part way
    od = geo_fresh(srv, "pds_loop")
    assert _with_now(geo_run) == 3
    assert (od / (NAME + ".part")).stat().st_size == 5000, "the partial download is kept"
    n = len(srv.sent)
    for h in (0.1, 1, 6, 23.9):                                             # launchd / a person rerunning it all day
        tp.new_run()
        assert _with_now(geo_run, WHEN + timedelta(hours=h)) == 0
    assert len(srv.sent) == n, "nothing sent within 24 h of an attempt"
    tp.new_run()
    assert _with_now(geo_run, WHEN + timedelta(hours=24.5)) == 4            # next day: resumed, cut, then the stub build
    later = srv.sent[n:]
    assert not any("list-type" in u for _, u, _ in later), "a .part is resumed without listing the bucket"
    gets = [h.get("Range") for m, u, h in later if m == "GET" and u.endswith(".pbf")]
    assert gets == ["bytes=5000-"], gets
    assert (od / US).exists() and not (od / NAME).exists()
    m = len(srv.sent)
    for d in (2, 5.9):
        tp.new_run()
        # the recorded cut is on disk: rebuilt from it (the stub build fails: 4), nothing sent
        assert _with_now(geo_run, WHEN + timedelta(days=d)) == 4
    assert len(srv.sent) == m, "no download within 6 days of a successful one"
    st = json.loads(OX.STATE.read_text())
    assert len(st["attempts"]) == 2, st
    OX.STATE.write_text("{not json")                                         # unreadable: no attempt
    tp.new_run()
    assert _with_now(geo_run, WHEN + timedelta(days=40)) == 0 and len(srv.sent) == m


def test_a_403_429_or_refused_connection_rests_the_host_and_nothing_retries():
    import urllib.error
    for i, (kind, answer) in enumerate((("list", 403), ("md5", 403), ("head", 429), ("get", 403),
                                         ("md5", urllib.error.URLError(ConnectionRefusedError(61, "refused"))),
                                         ("get", ConnectionRefusedError(61, "Connection refused")))):
        srv = Bucket(refuse=(kind, answer))
        geo_fresh(srv, f"pds_refused{i}")
        assert _with_now(geo_run) == 3, (kind, answer)
        n = len(srv.sent)
        from dealfinder import livefetch as lf
        assert lf.resting(f"https://{PDS}/2030/{NAME}"), (kind, answer, "rested on the ladder")
        tp.new_run()
        lf._REST.clear()                                                     # the shared rest file still holds it
        assert _with_now(geo_run, WHEN + timedelta(days=2)) == 3, (kind, answer)
        assert len(srv.sent) == n, (kind, answer, srv.sent[n:])


def test_a_missing_md5_ends_the_attempt_and_drops_its_part():
    srv = Bucket(md5_404=True)
    od = geo_fresh(srv, "pds_404")
    (od / "planet-300107.osm.pbf.part").write_bytes(BODY[:100])             # an earlier attempt's file, since deleted
    assert _with_now(geo_run) == 3
    assert [u.rsplit("/", 1)[1] for _, u, _ in srv.sent if "robots" not in u] == ["planet-300107.osm.pbf.md5"]
    assert not (od / "planet-300107.osm.pbf.part").exists()


def test_download_resumes_a_part_skips_a_whole_one_and_checks_md5():
    srv = Bucket()
    geo_fresh(srv, "pds_resume")
    d = TMP / "pds_dl"
    d.mkdir()
    (d / (NAME + ".part")).write_bytes(BODY[:1000])
    name, got = OX.find_dated(WHEN, d)                                       # (the .part: nothing listed)
    assert (name, got) == (NAME, BODY_MD5)
    r = OX.download(name, got, d)
    assert r["resumed_from"] == 1000 and (d / name).read_bytes() == BODY, r
    (d / name).rename(d / (name + ".part"))                                  # a whole .part (stopped at the md5)
    n = len(srv.sent)
    r = OX.download(name, got, d)
    assert [m for m, _, _ in srv.sent[n:]] == ["HEAD"], "a whole .part asks for no bytes"
    (d / name).unlink()
    try:
        OX.download(name, "0" * 32, d)
        raise AssertionError("a checksum mismatch must fail")
    except RuntimeError as e:
        assert "md5" in str(e) and not (d / (name + ".part")).exists()
    # never two planets on disk
    for f in ("planet-300107.osm.pbf", "planet-300107.osm.pbf.part", NAME + ".part", "us-300107.osm.pbf"):
        (d / f).write_bytes(b"x")
    assert sorted(OX.drop_other_planets(NAME, d)) == ["planet-300107.osm.pbf", "planet-300107.osm.pbf.part"]
    assert (d / (NAME + ".part")).exists() and (d / "us-300107.osm.pbf").exists()


def test_the_disk_check_counts_the_planet_and_the_cut():
    srv = Bucket()
    geo_fresh(srv, "pds_disk")
    d = TMP / "pds_disk_dl"
    d.mkdir()
    real, floor = OX.shutil.disk_usage, OX.MIN_FREE_BYTES
    OX.MIN_FREE_BYTES = 0
    OX.shutil.disk_usage = lambda p: type("U", (), {"free": len(BODY) + OX.SPARE_BYTES})()   # enough for the planet only
    try:
        OX.download(NAME, BODY_MD5, d)
        raise AssertionError("must refuse")
    except RuntimeError as e:
        assert "not enough disk" in str(e)
    finally:
        OX.shutil.disk_usage, OX.MIN_FREE_BYTES = real, floor


def test_a_download_stops_and_deletes_its_part_when_the_disk_runs_low():
    srv = Bucket()
    geo_fresh(srv, "pds_low")
    d = TMP / "pds_low_dl"
    d.mkdir()
    real, free = OX.shutil.disk_usage, [OX.MIN_FREE_BYTES * 9, OX.MIN_FREE_BYTES - 1]      # before the download, during it
    OX.shutil.disk_usage = lambda p: type("U", (), {"free": free.pop(0) if len(free) > 1 else free[0]})()
    try:
        OX.download(NAME, BODY_MD5, d)
        raise AssertionError("must stop")
    except RuntimeError as e:
        assert "GB free: stopped" in str(e) and not list(d.iterdir()), (e, list(d.iterdir()))
    free[:] = [OX.SPARE_BYTES - 1]                                           # no room for the cut
    for mine in (True, False):
        (d / NAME).write_bytes(BODY)
        try:
            OX.cut_us(d / NAME, BODY_MD5, "x.poly", d, delete_planet=mine)
            raise AssertionError("must not start")
        except RuntimeError as e:
            assert "for the cut" in str(e) and (d / NAME).exists() != mine, "a person's own file stays"
    OX.shutil.disk_usage = real


def test_review85_two_processes_claiming_at_once_make_one_attempt():
    import threading
    path = TMP / "geo_race" / "download-state.json"
    got, start = [], threading.Barrier(8)

    def claim():
        start.wait()
        got.append(OX.claim_attempt(path, now=WHEN.timestamp()))
    ths = [threading.Thread(target=claim) for _ in range(8)]
    for t in ths:
        t.start()
    for t in ths:
        t.join()
    assert sum(1 for g in got if g is None) == 1, got
    assert len(json.loads(path.read_text())["attempts"]) == 1


def test_review85_the_download_record_is_the_shared_folder_s_whatever_the_work_folder():
    import subprocess
    home = TMP / "home85"
    out = subprocess.run([sys.executable, "-c", "from dealfinder.atlas import osm_extract as X; print(X.STATE); "
                          "print(X.OSM_DIR)"], cwd=str(ROOT), capture_output=True, text=True, check=True,
                         env={**os.environ, "HOME": str(home), "ATLAS_DATA_DIR": str(TMP / "work-folder")}).stdout.splitlines()
    assert out[0] == str(home / "Library" / "Application Support" / "deals-api-data" / "osm" / "download-state.json"), out
    assert out[1] == str(TMP / "work-folder" / "osm")


def test_a_manual_planet_is_cut_and_left_in_place_and_a_us_file_is_built_as_is():
    srv = Bucket()
    od = geo_fresh(srv, "pds_manual")
    mine = TMP / "pds_manual_in"
    mine.mkdir()
    p = mine / NAME
    p.write_bytes(BODY)
    Path(str(p) + ".md5").write_text(f"{BODY_MD5}  {NAME}\n")
    built = []
    real = OX.build
    OX.build = lambda pbf, poly, out: built.append(pbf) or (_ for _ in ()).throw(RuntimeError("stub"))
    try:
        rc = _with_now(lambda: OX.run(force=True, do_switch=False, link=str(TMP / "none.sqlite"),
                                      areas_db=str(TMP / "none.db"), out_dir=od / "extracts", pbf=str(p)))
    finally:
        OX.build = real
    assert rc == 4 and built == [str(od / US)], (rc, built)
    assert p.exists(), "a person's planet file is left where it was"
    assert srv.sent == [], "the manual route sends nothing"


def test_a_local_pbf_is_checked_against_its_published_md5():
    p = TMP / "us-300119.osm.pbf"
    p.write_bytes(b"pbf bytes")
    Path(str(p) + ".md5").write_text(hashlib.md5(b"pbf bytes").hexdigest() + "  us-300119.osm.pbf\n")   # noqa: S324
    name, r = OX._local_pbf(str(p), None)
    assert name == "us-300119.osm.pbf" and r["local"], r
    try:
        OX._local_pbf(str(p), "0" * 32)
        raise AssertionError("a wrong md5 must fail")
    except RuntimeError as e:
        assert "md5" in str(e)


def test_the_build_module_needs_only_the_standard_library_and_osmium():
    for m in ("osm_build", "spots", "places", "zcta"):             # what it imports from here is held to the same
        lines = (ROOT / "dealfinder" / "atlas" / f"{m}.py").read_text().splitlines()
        got = {ln.split()[1].split(".")[0] for ln in lines if ln.startswith(("import ", "from "))}
        assert got - {""} <= sys.stdlib_module_names, (m, got)
        assert {ln for ln in lines if ln.startswith("from .")} <= {"from . import spots", "from . import places, zcta"}, m
    assert V.write_extract is __import__("dealfinder.atlas.osm_build", fromlist=["x"]).write_extract


# ------------------------------------------------------------------------------------- review of #83
def test_a_gone_venue_anything_hangs_on_is_held_and_only_a_bare_one_is_deleted_with_its_facts():
    con = fresh_db()
    la, lo = IN(0.5)
    venue(con, "node/1", "Harbor Tap", la, lo)
    venue(con, "node/11", "Kept Site", la + 0.001, lo, website="https://keptsite.example/")
    venue(con, "node/12", "Watched", la + 0.002, lo)
    con.execute("INSERT INTO page_watch (url, scope, owner) VALUES ('https://watched.example/hh', 'venue', 'node/12')")
    venue(con, "node/13", "Overridden", la + 0.003, lo)
    con.execute("INSERT INTO deal_override (at, deal_id, venue_id, status) VALUES ('2030-01-01', 'dx', 'node/13', "
                "'rejected')")
    venue(con, "node/14", "Rescreened", la + 0.004, lo)
    con.execute("INSERT INTO rescreen_site (url, owner) VALUES ('https://rescreened.example/', 'node/14')")
    venue(con, "node/15", "Bare", la + 0.005, lo)
    con.execute("INSERT INTO venue_facts (venue_id, field, value, layer) VALUES ('node/15', 'phone', '1', 'overture')")
    con.execute(f"INSERT INTO meta (k, v) VALUES ('{V.HOURS_META}node/15', '{{}}')")
    tile_row(con, T, "2029-12-01T00:00:00+00:00", n=2)               # (a load under half the last count is not trusted)
    con.commit()
    extract([("node", 1, la, lo, {"amenity": "bar", "name": "Harbor Tap"})])
    V.reload_from_extract([T], due_only=False)
    ids = {x[0] for x in con.execute("SELECT venue_id FROM venues")}
    assert {"node/11", "node/12", "node/13", "node/14"} <= ids and "node/15" not in ids, ids
    held = {h["venue_id"]: h for h in V.map_gone(con)}
    assert set(held) == {"node/11", "node/12", "node/13", "node/14"}, held
    assert {h["why"] for h in held.values()} == {"gone"}
    assert "website" in held["node/11"]["refs"] and "watch" in held["node/12"]["refs"], held
    assert "override" in held["node/13"]["refs"] and "rescreen" in held["node/14"]["refs"], held
    assert not con.execute("SELECT 1 FROM venue_facts WHERE venue_id='node/15'").fetchone(), "no orphaned facts"
    assert not con.execute(f"SELECT 1 FROM meta WHERE k='{V.HOURS_META}node/15'").fetchone()


def test_a_venue_moved_to_a_tile_outside_the_load_is_not_gone():
    con = fresh_db()
    la, lo = IN(0.5)
    venue(con, "node/7", "Mover", la, lo)                                   # nothing hangs on it: would be deleted
    tile_row(con, T, "2029-12-01T00:00:00+00:00", n=1)
    con.commit()
    far = V.tile_of(N + 0.05, (W + E) / 2)                                  # not in this load
    assert far != T
    extract([("node", 7, N + 0.05, (W + E) / 2, {"amenity": "bar", "name": "Mover"})])
    V.reload_from_extract([T], due_only=False)
    assert con.execute("SELECT 1 FROM venues WHERE venue_id='node/7'").fetchone(), "the extract still has it"
    assert V.map_gone(con) == []


def test_a_rename_to_another_business_holds_its_deals_and_a_spelling_change_does_not():
    from dealfinder.atlas import doubt
    con = fresh_db()
    la, lo = IN(0.5)
    venue(con, "node/21", "Burger King", la, lo, website="https://bk.example/")
    deal(con, "d21", "node/21")
    venue(con, "node/22", "Yong Su San Restaurant", la + 0.001, lo)
    deal(con, "d22", "node/22")
    tile_row(con, T, "2029-12-01T00:00:00+00:00", n=2)
    con.commit()
    rows = [("node", 21, la, lo, {"amenity": "fast_food", "name": "Chipotle"}),
            ("node", 22, la + 0.001, lo, {"amenity": "restaurant", "name": "Yong Su San"})]
    extract(rows)
    V.reload_from_extract([T], due_only=False)
    held = {h["venue_id"]: h for h in V.map_gone(con)}
    assert list(held) == ["node/21"] and held["node/21"]["why"] == "renamed", held
    assert held["node/21"]["old_name"] == "Burger King" and held["node/21"]["name"] == "Chipotle", held
    assert con.execute("SELECT website FROM venues WHERE venue_id='node/21'").fetchone()[0] == "https://bk.example/"
    assert doubt.doubts(con, ["d21", "d22"]) == {"d21": "map_renamed"}
    V.reload_from_extract([T], due_only=False)                              # a second reload: still the old name
    assert V.map_gone(con)[0]["old_name"] == "Burger King"
    extract([("node", 21, la, lo, {"amenity": "fast_food", "name": "Burger King"}), rows[1]],
            osm_date="2030-01-16T21:00:00Z")
    V.reload_from_extract([T], due_only=False)                              # the old name is back: the hold clears
    assert V.map_gone(con) == [] and doubt.doubts(con, ["d21"]) == {}
    assert V.same_business("La Colonial", "Le Colonial") and V.same_business("Taco Bell Cantina", "Taco Bell")
    assert not V.same_business("Mochinut", "SALT Burgers + Fries") and not V.same_business("Rubio's", "Taco Bell")
    # (2026-11-29) accents: the 2026-11-26 data renamed Roti to "Rōti Modern Mediterranean" (the same chain)
    assert V.same_business("Roti", "Rōti Modern Mediterranean") and V.same_business("Café Bloom", "Cafe Bloom")
    assert not V.same_business("Hekate Café & Elixir Lounge", "Macario")


def _renamed_world(old="Kestrel Rooftop Lounge", new="Kestrel Terrace", did="d31"):
    """Tile T with node/31 stored as `old`, its deal quoted from its own site, and the map now calling it `new`:
    (con, read, reload). read(text, days, path): a refresh read of one page `days` after the rename was first seen."""
    from dealfinder.atlas import page_store
    con = fresh_db()
    la, lo = IN(0.5)
    site = "https://venue.example"
    venue(con, "node/31", old, la, lo, website=site + "/")
    deal(con, did, "node/31")
    con.execute("INSERT INTO evidence (deal_id, url, host, kind, quote) VALUES (?,?,'venue.example','venue_site',?)",
                (did, site + "/specials", "$9 martinis every tuesday"))
    for p in ("/", "/specials"):
        con.execute("INSERT INTO page_watch (url, scope, owner, outcome, status, checked_at, next_due) VALUES "
                    "(?,'venue','node/31','unchanged_hash',200,'2020-01-01T00:00:00+00:00','2999-01-01T00:00:00+00:00')",
                    (site + p,))
    tile_row(con, T, "2029-12-01T00:00:00+00:00", n=1)
    con.commit()
    months = iter(range(1, 12))

    def reload(name, node=31):
        """The map gives node/31 this name (None: it lacks the venue; node: under another id). A neighbour stays."""
        extract([("node", 32, la + 0.001, lo, {"amenity": "bar", "name": "Harbor Grill"})] +
                ([("node", node, la, lo, {"amenity": "bar", "name": name})] if name else []),
                osm_date=f"2030-{next(months):02d}-15T21:00:00Z")
        V.reload_from_extract([T], due_only=False)

    def read(text, days=1, path="/specials"):
        first = con.execute("SELECT first_at FROM venue_map_gone WHERE venue_id='node/31'").fetchone()[0]
        at = (datetime.fromisoformat(first) + timedelta(days=days)).isoformat(timespec="seconds")
        assert page_store.keep(con, site + path, text + " " + "good food and good company by the water " * 12, "refresh",
                               at=at, force=True)
        con.commit()
    reload(new)
    assert V.map_gone(con)[0]["why"] == "renamed"
    return con, read, reload


OFFER = " join us, $9 martinis every tuesday "


def _held(con, did="d31"):
    from dealfinder.atlas import doubt
    return doubt.doubts(con, [did]).get(did)


def test_a_rename_is_served_once_its_own_page_gives_the_new_name_and_the_deal():
    from dealfinder.atlas import tiers
    con, read, reload = _renamed_world()
    assert _held(con) == "map_renamed", "no page read yet"
    due = {r[0] for r in con.execute("SELECT next_due FROM page_watch WHERE owner='node/31'")}
    assert due == {V.map_gone(con)[0]["first_at"]}, "its pages are due at the next refresh"
    read("kestrel terrace | official site" + OFFER, days=-tiers.STALE_DAYS - 1)
    assert _held(con) == "map_renamed", "read too long before the rename was seen"
    read("kestrel rooftop lounge | official site" + OFFER, days=-3)
    assert _held(con) == "map_renamed", "read shortly before it, under the old name"
    read("kestrel terrace | official site" + OFFER, days=-2)
    assert _held(con) is None, "the site had the new name before the map did"
    read("kestrel terrace | official site" + OFFER + "small plates and more " * 14 + "the kestrel rooftop lounge deck")
    assert _held(con) is None, "the two names share the business's own word"
    for text in ("kestrel terrace | formerly kestrel rooftop lounge, now closed" + "small plates and more " * 14 + OFFER,
                 "kestrel terrace, our restaurants" + " small plates and more" * 14 + " at kestrel rooftop lounge:" + OFFER):
        read(text)
        assert _held(con) == "map_renamed", f"the old name in the opening or by the deal: {text[:50]}"
    read("kestrel terrace | official site" + OFFER)
    assert _held(con) is None
    read("kestrel terrace has permanently closed", path="/")
    assert _held(con) == "map_renamed", "its home page says it closed"
    read("kestrel terrace | official site", days=2, path="/")
    assert _held(con) is None
    con.execute("UPDATE page_watch SET next_due='2999-01-01T00:00:00+00:00'")
    con.commit()
    reload("Kestrel Terrace")
    assert _held(con) is None and con.execute("SELECT MIN(next_due) FROM page_watch").fetchone()[0] > "2998", "asked once"
    read("kestrel terrace | official site, now with brunch", days=2)
    assert _held(con) == "map_renamed", "the newest text no longer states the deal"
    read("kestrel terrace | official site" + OFFER, days=3)
    con.execute("UPDATE page_watch SET outcome='failed', status=404, checked_at='2998-01-01T00:00:00+00:00' "
                "WHERE url LIKE '%/specials'")
    con.commit()
    assert _held(con) == "map_renamed", "the page is dead now"
    reload("Kestrel Rooftop Lounge")
    assert V.map_gone(con) == [] and _held(con) is None, "the name is back"


def test_a_replacement_stays_held_unless_the_page_is_the_new_business_s_own():
    con, read, _ = _renamed_world("Shabuto", "Velvet Heron")
    for i, (text, why) in enumerate((
            ("shabuto | hot pot" + OFFER, "only the old name: a site outlives its restaurant"),
            ("shabuto is now velvet heron!" + OFFER, "news of a takeover"),
            ("velvet heron and shabuto, two places" + OFFER, "a group's page with both"),
            ("pier 9 food hall, a hall by the water with many kitchens, long tables, live music and a view of the bay "
             "all year" + OFFER + "tenants: velvet heron", "a landlord's list"),
            ("velvet herons nest here" + OFFER, "part of another word")), 1):
        read(text, days=i)
        assert _held(con) == "map_renamed", why
    read("velvet heron | wine bar" + OFFER, days=9)
    assert _held(con) is None, "the new business's own deal"
    # the page names it only at the foot, as its home page does at the top
    read("menus" + " small plates and more" * 6 + OFFER + "velvet heron", days=10)
    assert _held(con) == "map_renamed"
    read("velvet heron | wine bar", days=10, path="/")
    assert _held(con) is None


def test_a_new_name_with_no_word_of_its_own_never_releases():
    for name in ("The Kitchen Bar", "Chicago Pizza", "Kai", "The Waterfront", "Quillmere"):
        con, read, _ = _renamed_world("Shabuto", name)
        con.execute("INSERT OR REPLACE INTO meta (k, v) VALUES (?, ?)", (f"places:{T}", json.dumps([["Quillmere", *IN(0.5)]])))
        read(name.lower() + " | official site" + OFFER)
        assert _held(con) == "map_renamed", name


def _map_row(con):
    return next((dict(h) for h in V.map_gone(con) if h["venue_id"] == "node/31"), None)


def test_a_rename_survives_the_venue_leaving_the_map_and_coming_back():
    con, read, reload = _renamed_world("Shabuto", "Velvet Heron")
    began = _map_row(con)["first_at"]
    for _ in range(2):                       # (a second reload without it changes nothing)
        reload(None)
        h = _map_row(con)
        assert (h["why"], h["old_name"], h["first_at"]) == ("gone", "Shabuto", began) and _held(con) == "map_gone"
    read("velvet heron | wine bar" + OFFER)
    assert _held(con) == "map_gone", "a page never clears a venue the map lacks"
    read("shabuto | hot pot" + OFFER, days=2)
    reload("Velvet Heron")
    h = _map_row(con)
    assert (h["why"], h["old_name"], h["name"], h["first_at"]) == ("renamed", "Shabuto", "Velvet Heron", began)
    assert _held(con) == "map_renamed", "still the old business's deal"
    read("velvet heron | wine bar" + OFFER, days=3)
    assert _held(con) is None, "the new business's own deal"


def test_after_a_gone_spell_the_old_name_clears_a_rename_and_a_third_name_does_not():
    con, _, reload = _renamed_world("Shabuto", "Velvet Heron")
    reload(None)
    reload("Blue Marlin")
    assert (_map_row(con)["why"], _map_row(con)["old_name"]) == ("renamed", "Shabuto") and _held(con) == "map_renamed"
    reload(None)
    reload("Shabuto")
    assert _map_row(con) is None and _held(con) is None
    reload(None)
    assert (_map_row(con)["why"], _map_row(con)["old_name"]) == ("gone", None)
    reload("Shabuto")
    assert _map_row(con) is None and _held(con) is None, "a venue never renamed comes back as before"


def test_a_renamed_venue_the_map_moved_to_another_id_keeps_its_hold():
    """'remapped' holds nothing, so the old business's deal would be served under the new id."""
    con, _, reload = _renamed_world("Shabuto", "Velvet Heron")
    reload("Velvet Heron", node=41)
    assert (_map_row(con)["why"], _map_row(con)["old_name"]) == ("gone", "Shabuto") and _held(con) == "map_gone"


def test_a_renamed_venue_that_returns_with_nothing_of_the_old_business_is_not_listed():
    con, _, reload = _renamed_world("Shabuto", "Velvet Heron")
    reload(None)
    for t, c in (("deals", "venue_id"), ("page_watch", "owner")):
        con.execute(f"DELETE FROM {t} WHERE {c}='node/31'")
    con.execute("UPDATE venues SET website=NULL WHERE venue_id='node/31'")
    con.commit()
    reload("Velvet Heron")
    assert _map_row(con) is None, "a deal found later is the new business's own"


def _pin(con, name, was, at):
    from dealfinder.atlas import site_finder as F
    con.execute("INSERT OR REPLACE INTO venue_facts (venue_id, field, value, layer, release, at) VALUES "
                "('node/31','name',?,?,?,?)", (name, F.LAYER, was, at))
    con.commit()


def test_the_finder_s_own_rename_is_not_a_rename_on_the_map():
    """The finder renamed the venue, then a reload took the map's old name for a rename (Tokyo ToGo, listed 2026-12-19,
    pinned 12-16): the next reload clears it."""
    con, _, reload = _renamed_world("Velvet Heron", "Shabuto")
    _pin(con, "Velvet Heron", "Shabuto", "2020-01-01T00:00:00+00:00")
    reload("Shabuto")
    assert V.map_gone(con) == [] and _held(con) is None
    assert con.execute("SELECT name FROM venues WHERE venue_id='node/31'").fetchone()[0] == "Velvet Heron"
    reload("Blue Marlin")
    assert V.map_gone(con)[0]["name"] == "Blue Marlin", "a third name on the map is a rename"


def test_a_pin_written_after_the_rename_was_listed_does_not_clear_it():
    con, _, reload = _renamed_world("Shabuto", "Velvet Heron")
    _pin(con, "Shabuto", "Velvet Heron", "2998-01-01T00:00:00+00:00")
    reload("Velvet Heron")
    assert V.map_gone(con)[0]["name"] == "Velvet Heron" and _held(con) == "map_renamed"


def _places(con, *names):
    con.execute("INSERT OR REPLACE INTO meta (k, v) VALUES (?, ?)", (f"places:{T}", json.dumps([[n, *IN(0.5)] for n in names])))
    con.commit()


def test_a_place_the_two_names_share_does_not_make_them_one_business():
    con, read, _ = _renamed_world("Quillmere Oyster Room", "Quillmere Thai Noodles")
    _places(con, "Quillmere")
    for text in ("quillmere thai noodles | formerly quillmere oyster room, now closed" + OFFER,
                 "quillmere thai noodles | official site" + OFFER):
        read(text)
        assert _held(con) == "map_renamed", text
    con, read, _ = _renamed_world("Chicago Oyster Room", "Chicago Velvet Heron")       # a place of the fixed list
    read("chicago velvet heron | official site" + OFFER)
    assert _held(con) == "map_renamed"


def test_the_old_name_by_its_own_word_keeps_the_hold():
    old = "Shabuto Japanese Hot Pot"
    far = " small plates and seasonal cooking" * 40
    for text, held in (
            ("velvet heron | wine bar" + far + " at shabuto:" + OFFER + far, True),          # beside the deal
            ("velvet heron | wine bar" + far + OFFER + "only at shabuto" + far, True),
            ("velvet heron | wine bar, the new shabuto" + far + OFFER, True),                # in the opening
            ("velvet heron | wine bar" + far + OFFER + far + " once shabuto japanese hot pot", True),   # whole, anywhere
            ("velvet heron | wine bar" + far + OFFER + far + " shabuto salad $9", False)):   # a dish elsewhere
        con, read, _ = _renamed_world(old, "Velvet Heron")
        read(text)
        assert _held(con) == ("map_renamed" if held else None), text[:60]


def test_an_old_name_with_no_word_of_its_own_cannot_be_ruled_out():
    for old in ("Kai Sushi", "The Corner Bar", "Chicago Pizza"):
        con, read, _ = _renamed_world(old, "Velvet Heron")
        read("velvet heron | wine bar" + OFFER)
        assert _held(con) == "map_renamed", old


def test_a_new_name_of_only_place_words_never_releases():
    con, read, _ = _renamed_world("Shabuto", "Quillmere Yards")
    _places(con, "Quillmere Yards")
    read("quillmere yards | official site" + OFFER)
    assert _held(con) == "map_renamed"
    con, read, _ = _renamed_world("Shabuto", "Quillmere Ramen")
    _places(con, "Quillmere Yards")
    read("quillmere ramen | official site" + OFFER)
    assert _held(con) is None, "a place and what it serves is a name"


def test_a_page_that_refused_or_says_it_closed_is_no_confirmation():
    con, read, _ = _renamed_world("Shabuto", "Velvet Heron")
    read("velvet heron | wine bar" + OFFER)
    assert _held(con) is None
    for outcome in ("refused", "skipped", "failed", "thin"):
        con.execute("UPDATE page_watch SET outcome=?, checked_at='2998-01-01T00:00:00+00:00'", (outcome,))
        con.commit()
        assert _held(con) == "map_renamed", outcome
    con, read, _ = _renamed_world()
    read("kestrel terrace | official site" + OFFER + "kestrel rooftop lounge has permanently closed")
    assert _held(con) == "map_renamed"


def test_a_gone_venue_s_deals_stay_held_whatever_its_own_site_says_until_the_map_or_the_owner():
    from dealfinder.atlas import doubt
    con = fresh_db()
    extract(seed_old_tile(con))
    V.reload_from_extract([T], due_only=False)
    g = V.map_gone(con)[0]
    assert g["venue_id"] == "node/3" and g["why"] == "gone"
    assert doubt.doubts(con, ["d3"]) == {"d3": "map_gone"}
    assert doubt.counts(con)["map_gone"] == 1
    later = "2999-01-01T00:00:00+00:00"                                     # after the hold began, whatever the clock
    con.execute("INSERT INTO deal_refresh (deal_id, url, confirmed_at) VALUES ('d3', 'https://gone.example/hh', ?)",
                (later,))
    con.execute("INSERT INTO site_page (url, site, role, venue_id, read_at, src, status) VALUES "
                "('https://gone.example/', 'gone.example', 'home', 'node/3', ?, 'watch', 'ok')", (later,))
    con.execute("INSERT INTO venue_site_identity (venue_id, site, identity) VALUES ('node/3', 'gone.example', "
                "'multi_location')")
    con.commit()
    assert doubt.doubts(con, ["d3"]) == {"d3": "map_gone"}, "a chain's site cannot confirm one branch"
    # (review of #85) Ghost Burger: OSM disused, its own site (identity `matches`) still states the old address and
    # phone while saying it moved. A confirming read of that site no longer re-serves the old location.
    con.execute("UPDATE venue_site_identity SET identity='matches' WHERE venue_id='node/3'")
    con.commit()
    assert doubt.doubts(con, ["d3"]) == {"d3": "map_gone"}, "a page read alone never clears a map_gone hold"
    from dealfinder.atlas import overrides
    con.execute("INSERT INTO deal_override (at, deal_id, venue_id, status, reason, by) VALUES (?,?,?,?,?,?)",
                (later, "d3", "node/3", "restore", "owner checked: open", "owner"))
    con.commit()
    assert doubt.doubts(con, ["d3"]) == {}, "the owner's restore lifts it"
    assert overrides is not None


def test_compare_blocks_a_swap_the_net_count_hides():
    rows = [("node", i, *IN(0.1 + i / 400), {"amenity": "restaurant", "name": f"R{i}"}) for i in range(1, 101)]
    old = extract(rows, "2030-01-01T21:00:00Z", str(TMP / "old_s.sqlite"))
    swapped = rows[10:] + [("node", 500 + i, *IN(0.1 + i / 400), {"amenity": "bar", "name": f"B{i}"}) for i in range(10)]
    new = extract(swapped, "2030-01-15T21:00:00Z", str(TMP / "new_s.sqlite"))
    c = OX.compare(old, new, [("Testville", [T])], 5.0)
    assert c["areas"][0]["drop_pct"] == 0.0 and c["areas"][0]["removed_pct"] == 10.0 and not c["ok"], c


def _remap_world(con, la, lo):
    """Queenstown Bistro (node/21, 4 kinds of state on it) redrawn as way/31, 0 m; Arbella 80 m off; Shut Diner gone."""
    venue(con, "node/21", "Queenstown Bistro", la, lo, website="https://queenstown.example/", amenity="restaurant")
    deal(con, "q1", "node/21")
    con.execute("INSERT INTO deal_override (at, deal_id, venue_id, status, reason, by) VALUES "
                "('2029-12-02T00:00:00+00:00', 'q1', 'node/21', 'unserved', 't', 'owner')")
    con.execute("INSERT INTO site_page (url, site, role, venue_id, read_at, src, status) VALUES "
                "('https://queenstown.example/', 'queenstown.example', 'home', 'node/21', '2029-12-01', 'watch', 'ok')")
    con.execute("INSERT INTO venue_site_identity (venue_id, site, identity) VALUES ('node/21', 'queenstown.example', "
                "'matches')")
    con.execute("INSERT INTO venue_facts (venue_id, field, value, layer) VALUES ('node/21', 'phone', '1', 'overture')")
    venue(con, "node/22", "Arbella", la + 0.001, lo, amenity="bar")
    deal(con, "a1", "node/22")
    venue(con, "node/23", "Shut Diner", la + 0.002, lo, amenity="restaurant")
    deal(con, "s1", "node/23")
    tile_row(con, T, "2029-12-01T00:00:00+00:00", n=3)
    con.commit()


def _state_of(con):
    q = lambda sql: [tuple(r) for r in con.execute(sql)]                   # noqa: E731
    return {"venues": q("SELECT venue_id, name, ROUND(lat, 6), website FROM venues ORDER BY venue_id"),
            "gone": q("SELECT venue_id, why, new_id, first_at FROM venue_map_gone ORDER BY venue_id"),
            "deals": q("SELECT deal_id, venue_id FROM deals ORDER BY deal_id"),
            "over": q("SELECT deal_id, venue_id FROM deal_override ORDER BY change_id"),
            "pages": q("SELECT url, venue_id FROM site_page ORDER BY url"),
            "ident": q("SELECT venue_id, site FROM venue_site_identity ORDER BY venue_id"),
            "facts": q("SELECT venue_id, field FROM venue_facts ORDER BY venue_id, field")}


def test_a_venue_redrawn_under_a_new_id_is_listed_remapped_and_its_deals_keep_serving():
    """(2026-11-29, Geofabrik A/B) Queenstown Bistro: node/1422665899 lost its tags and the same restaurant is now
    way/128836273, 0 m away. The old id is listed 'remapped' (new_id set), not held; a gone venue with no
    same-business neighbour, or one 80 m off, is still held as 'gone'. (review of #85) The new id's element is written
    under the old id: one venue row, with its website, deals, override, site pages, identity and facts where they
    were; a second and third reload change nothing."""
    from dealfinder.atlas import doubt
    con = fresh_db()
    la, lo = IN(0.5)
    _remap_world(con, la, lo)
    rows = [("way", 31, la + 0.00002, lo, {"amenity": "restaurant", "name": "Queenstown Bistro"}),
            ("node", 32, la + 0.001 + 0.00072, lo, {"amenity": "bar", "name": "Arbella"}),   # ~80 m north: too far
            ("node", 33, la + 0.003, lo, {"amenity": "cafe", "name": "Other Cafe"})]
    extract(rows)
    V.reload_from_extract([T], due_only=False)
    held = {h["venue_id"]: h for h in V.map_gone(con)}
    assert held["node/21"]["why"] == "remapped" and held["node/21"]["new_id"] == "way/31", held["node/21"]
    assert held["node/22"]["why"] == "gone" and held["node/23"]["why"] == "gone", held
    h = doubt.map_holds(con, ["q1", "a1", "s1"])
    assert "q1" not in h and h["a1"][0] == "map_gone" and h["s1"][0] == "map_gone", h
    st = _state_of(con)
    ids = [v[0] for v in st["venues"]]
    assert "way/31" not in ids and "node/21" in ids, ids
    q = [v for v in st["venues"] if v[0] == "node/21"][0]
    assert q[3] == "https://queenstown.example/" and q[2] == round(la + 0.00002, 6), q   # the new geometry, its site
    assert ("q1", "node/21") in st["deals"] and st["over"] == [("q1", "node/21")]
    assert st["pages"] == [("https://queenstown.example/", "node/21")] and ("node/21", "phone") in st["facts"]
    for _ in range(2):                                                      # stable: no flip-flop, no duplicate
        V.reload_from_extract([T], due_only=False)
        assert _state_of(con) == st, (_state_of(con), st)
    # the old id itself back on the map: the listing ends, the venue is plain again
    extract([("node", 21, la, lo, {"amenity": "restaurant", "name": "Queenstown Bistro"})] + rows[1:],
            osm_date="2030-01-16T21:00:00Z")
    V.reload_from_extract([T], due_only=False)
    assert "node/21" not in {h["venue_id"] for h in V.map_gone(con)}
    assert doubt.map_holds(con, ["q1"]) == {}


def test_review85_remap_near_misses_are_held_not_served_as_the_old_venue():
    """A gone venue is NOT taken as redrawn when the candidate is: a new tenant with a similar name at the same spot;
    another stored branch of the chain within 50 m; the same name across the street (another street number); the
    same name in another category; two qualifying candidates; or the same name 60 m off. A stored bare duplicate
    stating the same street address (Islands: node and way both mapped) IS merged."""
    from dealfinder.atlas import doubt
    con = fresh_db()
    la, lo = IN(0.3)
    d = 0.00009                                                             # ~10 m of latitude
    cases = {   # old id: (name, amenity, addr, lat offset)
        "node/40": ("Joe's Pizza", "restaurant", None, 0),
        "node/50": ("Starbucks", "cafe", "100 Main Street", 10 * d),
        "node/60": ("Taco Spot", "fast_food", "200 Main Street", 20 * d),
        "node/70": ("Dunkin'", "fast_food", None, 30 * d),
        "node/80": ("Pho Ha", "restaurant", None, 40 * d),
        "node/90": ("Lone Star", "bar", None, 50 * d),
        "node/100": ("Islands", "restaurant", "2441 Fenton Parkway", 70 * d),
        "node/110": ("Subway", "fast_food", None, 90 * d),
    }
    for vid, (nm, am, ad, off) in cases.items():
        venue(con, vid, nm, la + off, lo, website=f"https://{vid.replace('/', '')}.example/", amenity=am, addr=ad)
        deal(con, "d" + vid.split("/")[1], vid)
    # another branch already stored, 30 m east, with its own site and deal
    venue(con, "node/51", "Starbucks", la + 10 * d, lo + 0.00037, website="https://starbucks.example/s51",
          amenity="cafe", addr="120 Main Street")
    deal(con, "d51", "node/51")
    # a branch with no address on either: only "it was stored before this load" tells it from a redraw
    venue(con, "node/111", "Subway", la + 90 * d + 3 * d, lo, website="https://subway.example/s111", amenity="fast_food")
    # Islands' way, stored bare (no site, nothing on it), the same street address written longer
    venue(con, "way/101", "Islands", la + 70 * d + 0.0001, lo, amenity="restaurant", addr="2441 Fenton Pkwy, San Diego")
    tile_row(con, T, "2029-12-01T00:00:00+00:00", n=9)
    con.commit()
    tag = lambda nm, am, ad=None: {"amenity": am, "name": nm, **({"addr:housenumber": ad.split()[0],   # noqa: E731
                                   "addr:street": " ".join(ad.split()[1:])} if ad else {})}
    rows = [("node", 41, la, lo, tag("Joe's Pizzeria", "restaurant")),
            ("node", 51, la + 10 * d, lo + 0.00037, tag("Starbucks", "cafe", "120 Main Street")),
            ("node", 61, la + 20 * d, lo + 0.0003, tag("Taco Spot", "fast_food", "205 Main Street")),
            ("node", 71, la + 30 * d, lo, tag("Dunkin'", "cafe")),
            ("node", 81, la + 40 * d + d, lo, tag("Pho Ha", "restaurant")),
            ("node", 82, la + 40 * d - d, lo, tag("Pho Ha", "restaurant")),
            ("node", 91, la + 50 * d + 6 * d, lo, tag("Lone Star", "bar")),
            ("way", 101, la + 70 * d + 0.0001, lo, tag("Islands", "restaurant", "2441 Fenton Pkwy")),
            ("node", 111, la + 90 * d + 3 * d, lo, tag("Subway", "fast_food"))]
    extract(rows)
    V.reload_from_extract([T], due_only=False)
    held = {h["venue_id"]: (h["why"], h["new_id"]) for h in V.map_gone(con)}
    for vid in ("node/40", "node/50", "node/60", "node/70", "node/80", "node/90", "node/110"):
        assert held.get(vid) == ("gone", None), (vid, held.get(vid))
    assert held["node/100"] == ("remapped", "way/101"), held
    ids = {r[0] for r in con.execute("SELECT venue_id FROM venues")}
    assert "way/101" not in ids and "node/100" in ids and "node/51" in ids and "node/41" in ids, ids
    h = doubt.map_holds(con, ["d40", "d50", "d51", "d60", "d70", "d80", "d90", "d100", "d110"])
    assert set(h) == {"d40", "d50", "d60", "d70", "d80", "d90", "d110"}, h
    assert con.execute("SELECT website FROM venues WHERE venue_id='node/100'").fetchone()[0] == "https://node100.example/"
    V.reload_from_extract([T], due_only=False)
    assert {h["venue_id"]: (h["why"], h["new_id"]) for h in V.map_gone(con)} == held, "a second reload is stable"
    # a stored duplicate with its own deal is another venue: never merged
    con2 = fresh_db()
    venue(con2, "node/100", "Islands", la, lo, website="https://islands.example/", amenity="restaurant",
          addr="2441 Fenton Parkway")
    deal(con2, "e1", "node/100")
    venue(con2, "way/101", "Islands", la + 0.0001, lo, amenity="restaurant", addr="2441 Fenton Parkway")
    deal(con2, "e2", "way/101")
    tile_row(con2, T, "2029-12-01T00:00:00+00:00", n=2)
    con2.commit()
    extract([("way", 101, la + 0.0001, lo, tag("Islands", "restaurant", "2441 Fenton Parkway"))])
    V.reload_from_extract([T], due_only=False)
    assert [(h["venue_id"], h["why"]) for h in V.map_gone(con2)] == [("node/100", "gone")]


def test_review85_folded_names_differ_when_more_than_accents_case_or_punctuation_differ():
    eq = [("Rōti", "Roti"), ("Café Luna", "CAFE LUNA"), ("Crêpe-Café", "Crepe Cafe"), ("Pho Hòa", "Pho Hoa"),
          ("Señor Frog's", "Senor Frog"), ("Bar & Grill", "Bar and Grill"), ("Zoë’s Kitchen", "Zoe's Kitchen")]
    ne = [("Pho Hoa", "Pho Hung"), ("Señor Taco", "Senor Tacos"), ("Kōji", "Koji Bar"), ("Café Luna", "Cafe Lune"),
          ("Joe's Pizza", "Joe's Pizzeria"), ("麻辣烫", "老王饺子"), ("Ресторан Москва", "Ресторан Киев"),
          ("Smørrebrød", "Smorrebrod Hus"), ("Dunkin'", "Dunkin Donuts"), ("", ""), ("!!!", "???")]
    for a, b in eq:
        assert V._fold_name(a) == V._fold_name(b) and V._fold_name(a), (a, b)
    for a, b in ne:
        assert V._fold_name(a) != V._fold_name(b) or not V._fold_name(a), (a, b)
    # same_business (the rename rule): no name, or two all-CJK names, is not "the same business" any more
    assert not V.same_business("麻辣烫", "老王饺子") and not V.same_business("", "") and V.same_business("麻辣烫", "麻辣烫")
    assert not V.same_business("Hekate Café & Elixir Lounge", "Macario")
    assert not V.same_business("Mochinut", "Momentum Coffee") and not V.same_business("Gemini Grill", "Sophia Steak")
    assert V.same_business("Rōti Modern Mediterranean", "Roti")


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
