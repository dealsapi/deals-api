"""Offline tests for the US-only scope (dealfinder/atlas/scope.py, `jobs drop-non-us`, the serving guard).

No network, no LLM, no date dependence. Each test runs on the module's temporary atlas DB.

    .venv/bin/python tests/atlas/test_scope.py
"""
import _nomodel  # noqa: F401  (review of #81) first: no test reaches a model (tests/atlas/_nomodel.py)
import json
import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TMP = Path(tempfile.mkdtemp(prefix="atlas_scope_"))
os.environ["DEALFINDER_ATLAS_DB"] = str(TMP / "atlas.db")
os.environ["ATLAS_REST_FILE"] = str(TMP / "rests.json")
os.environ["ATLAS_OSM_EXTRACT"] = "0"           # hermetic: never the machine's local OSM extract
os.environ["DEALFINDER_PUBLIC"] = "1"           # no outbound geocoder calls
sys.path.insert(0, str(ROOT))

from dealfinder.atlas import scope, store  # noqa: E402
from dealfinder.atlas import venues as V  # noqa: E402

V._nominatim = lambda *a, **k: (_ for _ in ()).throw(OSError("no network in tests"))

# (name, lat, lon): seen in the 2026-11-27 store, kept or dropped
ABROAD = [("Bianco43, London", 51.5115, -0.1229), ("Lord Gladstone, Sydney", -33.8935, 151.1951),
          ("Dopa, Rouse Hill", -33.6889, 150.9202), ("Rec Room, Toronto", 43.6422, -79.3866),
          ("Windsor, Ouellette Ave", 42.31501, -83.0376), ("Ciudad Juarez", 31.74415, -106.48622),
          ("Nuevo Laredo", 27.48207, -99.51717), ("Wellington, Cuba St", -41.29506, 174.7749),
          ("Dublin, College Green", 53.34406, -6.26007), ("Paris, Rue aux Ours", 48.86317, 2.35136),
          ("Tijuana, Zona Rio", 32.5265, -117.0236), ("Vancouver", 49.2827, -123.1207)]
TERRITORIES = [("San Juan, PR", 18.4655, -66.1057), ("Hagatna, GU", 13.4757, 144.7489),
               ("Charlotte Amalie, VI", 18.3419, -64.9307), ("Pago Pago, AS", -14.2756, -170.702)]
HOME = [("San Ysidro, Church's Chicken", 32.5506, -117.03702), ("Otay Mesa, Jack in the Box", 32.55396, -116.94239),
        ("El Paso, Chilibox", 31.75612, -106.49373), ("Laredo, Zaragoza Grill", 27.50202, -99.50628),
        ("Detroit, Andiamo Riverfront", 42.32819, -83.0394), ("Buffalo", 42.8864, -78.8784),
        ("Point Roberts, WA", 48.9853, -123.0681), ("Northwest Angle, MN", 49.3497, -95.0644),
        ("Anchorage", 61.2181, -149.9003), ("Honolulu", 21.3069, -157.8583), ("Adak, AK (west of 180)", 51.88, -176.65),
        ("Washington, DC", 38.9072, -77.0369), ("Manhattan", 40.7359, -73.9911), ("Imperial Beach", 32.5769, -117.1316),
        ("Calexico", 32.6789, -115.4989), ("Nogales, AZ", 31.3404, -110.9343), ("Brownsville", 25.9017, -97.4975),
        ("Blaine, WA", 48.9937, -122.7471), ("Sault Ste. Marie, MI", 46.4953, -84.3453), ("Key West", 24.5551, -81.78)]


def test_in_us_points():
    for name, la, lo in HOME:
        assert scope.in_us(la, lo), f"{name} is in the US"
    for name, la, lo in ABROAD + TERRITORIES:
        assert not scope.in_us(la, lo), f"{name} is not in the 50 states + DC"
    assert not scope.in_us(30.0, -40.0), "at sea"
    assert not scope.in_us(None, None) and not scope.in_us("x", 1) and not scope.in_us(float("nan"), 0)
    assert scope.in_us(51.88, 183.35), "a longitude past 180 wraps (Adak)"


def test_census_outline_rescues_a_zone_error():
    # El Paso's Census place outline holds a point even if the zone polygons were to say Mexico
    real = scope._tz
    scope._in_us.cache_clear()
    try:
        scope._tz = lambda lat, lon: "America/Ciudad_Juarez"
        assert scope.in_us(31.75612, -106.49373), "inside the bundled El Paso / Texas outline"
        assert not scope.in_us(31.74415, -106.48622 - 0.02), "Juarez: outside every bundled outline"
        scope._tz = lambda lat, lon: None          # the zone library missing: generous boxes, never the whole country
        assert scope.in_us(40.7, -74.0) and not scope.in_us(51.5, -0.12)
    finally:
        scope._tz = real
        scope._in_us.cache_clear()


def _venue(con, vid, name, lat, lon, site=None):
    con.execute("INSERT OR REPLACE INTO venues (venue_id, name, norm_name, lat, lon, cell, website, addr, source) "
                "VALUES (?,?,?,?,?,?,?,?, 'osm')", (vid, name, name.lower(), lat, lon, store.cell_of(lat, lon), site, ""))


def _deal(con, vid, title, url):
    return store.upsert_deal(con, {"scope": "venue", "venue_id": vid, "title": title, "deal_type": "happy_hour",
                                   "start_time": "16:00", "end_time": "19:00", "trust": "reported"},
                             {"daypart": ["happy_hour"], "category": ["drinks"]},
                             [{"url": url, "host": url.split("/")[2], "kind": "venue_site", "quote": title, "page_confirmed": 1}])


def _watch(con, url, owner, outcome="unchanged_hash", error=None):
    con.execute("INSERT OR REPLACE INTO page_watch (url, scope, owner, outcome, error, checked_at, next_due) "
                "VALUES (?, 'venue', ?, ?, ?, '2000-01-01T00:00:00+00:00', '2000-01-01T00:00:00+00:00')",
                (url, owner, outcome, error))


def test_drop_non_us_dry_run_apply_idempotent():
    con = store.connect()
    _venue(con, "node/uk1", "Bianco43", 51.5115, -0.1229, "https://bianco43.example/")
    _venue(con, "node/ca1", "Rec Room", 43.6422, -79.3866, "https://recroom.example/")
    _venue(con, "node/us1", "Border Bar", 32.5506, -117.03702, "https://borderbar.example/")
    _venue(con, "node/us2", "Riverfront", 42.32819, -83.0394, "https://riverfront.example/")
    con.commit()
    # the deal write itself refuses an active row abroad (written expired): the first line
    uk = _deal(con, "node/uk1", "£5 cocktails 4-7pm", "https://bianco43.example/offers")
    assert con.execute("SELECT status FROM deals WHERE deal_id=?", (uk,)).fetchone()[0] == "expired"
    # rows stored before the fix: put them back to active as the old store has them
    con.execute("UPDATE deals SET status='active' WHERE deal_id=?", (uk,))
    ca = _deal(con, "node/ca1", "$6 pints 3-6pm", "https://recroom.example/hh")
    con.execute("UPDATE deals SET status='active' WHERE deal_id=?", (ca,))
    us = _deal(con, "node/us1", "$5 margaritas 4-7pm", "https://borderbar.example/hh")
    us2 = _deal(con, "node/us2", "$4 drafts 3-6pm", "https://riverfront.example/hh")
    assert con.execute("SELECT status FROM deals WHERE deal_id=?", (us,)).fetchone()[0] == "active"
    _watch(con, "https://bianco43.example/offers", "node/uk1")
    _watch(con, "https://recroom.example/", "node/ca1", "screened_none", "no_offer_stored")
    _watch(con, "https://recroom.example/hh", "node/ca1", "screened_none", "no_offers")
    _watch(con, "https://borderbar.example/hh", "node/us1")
    con.execute("INSERT INTO deal_override (at, deal_id, venue_id, status, reason, by) VALUES "
                "('2026-11-01T00:00:00+00:00', ?, 'node/uk1', 'unserved', 'owner', 'owner')", (uk,))
    con.execute("INSERT INTO page_reread (url, asked_at) VALUES ('https://bianco43.example/offers', '2026-11-01')")
    con.commit()
    before = {r[0]: tuple(r) for r in con.execute("SELECT * FROM deal_override")}

    dry = scope.drop_non_us(con, apply=False, sample=5)
    assert (dry["venues_out"], dry["to_mark"], dry["deals_to_retire"], dry["pages_to_stop"]) == (2, 2, 2, 3), dry
    assert set(dry["by_country"]) == {"GB", "CA"} and {s["venue_id"] for s in dry["sample"]} == {"node/uk1", "node/ca1"}
    assert con.execute("SELECT COUNT(*) FROM deals WHERE status='active'").fetchone()[0] == 4, "a dry run writes nothing"
    assert not scope.marked(con)

    res = scope.drop_non_us(con, apply=True)
    assert (res["marked"], res["retired"], res["pages_stopped"]) == (2, 2, 3), res
    st = dict(con.execute("SELECT deal_id, status FROM deals"))
    assert st[uk] == st[ca] == "expired" and st[us] == st[us2] == "active"
    assert {r[0]: tuple(r) for r in con.execute("SELECT * FROM deal_override")} == before, "overrides left in place"
    pw = {r[0]: (r[1], r[2]) for r in con.execute("SELECT url, outcome, error FROM page_watch")}
    assert pw["https://bianco43.example/offers"] == ("screened_none", "out_of_scope")
    assert pw["https://recroom.example/"] == pw["https://recroom.example/hh"] == ("screened_none", "out_of_scope")
    assert pw["https://borderbar.example/hh"] == ("unchanged_hash", None)
    assert con.execute("SELECT result FROM page_reread").fetchone()[0] == "out_of_scope"
    mark = con.execute("SELECT country, deals, pages FROM venue_out_of_scope WHERE venue_id='node/ca1'").fetchone()
    assert mark[0] == "CA" and json.loads(mark[1]) == [ca]
    # (review of #76) needs_extract kept too (the 4th field), so `--undo` restores the page exactly
    assert sorted(p[:3] for p in json.loads(mark[2])) == [["https://recroom.example/", "screened_none", "no_offer_stored"],
                                                          ["https://recroom.example/hh", "screened_none", "no_offers"]], \
        "the old state kept"
    # the refresh and the rescreen no longer pick their pages
    from dealfinder.atlas import refresh, rescreen
    owners = {p["owner"] for p in refresh.targets(con, due_only=False)} | {p["owner"] for p in rescreen.candidates(con)}
    assert not owners & {"node/uk1", "node/ca1"} and "node/us1" in owners, owners

    again = scope.drop_non_us(con, apply=True)
    assert (again["to_mark"], again["deals_to_retire"], again["pages_to_stop"], again["marked"]) == (0, 0, 0, 0), again
    assert again["already_marked"] == 2


def test_jobs_cli_dry_run_prints_counts():
    import contextlib
    import io
    from dealfinder.atlas import jobs
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = jobs.main(["drop-non-us", "--dry-run"])
    out = json.loads(buf.getvalue())
    assert rc == 0 and out["apply"] is False and "venues_out" in out and "by_country" in out


def test_map_load_keeps_only_the_us_side_of_a_border_tile():
    # a tile across the Detroit River: the Detroit venue is stored, the Windsor one is not
    els = [{"type": "node", "id": 9001, "lat": 42.32819, "lon": -83.0394, "tags": {"amenity": "restaurant", "name": "Riverfront Grill"}},
           {"type": "node", "id": 9002, "lat": 42.31501, "lon": -83.0376, "tags": {"amenity": "bar", "name": "Hustle 507"}}]
    tiles = sorted({V.tile_of(e["lat"], e["lon"]) for e in els})
    V._store_tiles(tiles, els)
    con = store.connect()
    got = {r[0] for r in con.execute("SELECT venue_id FROM venues WHERE venue_id IN ('node/9001', 'node/9002')")}
    assert got == {"node/9001"}, got


def test_serving_guard_never_returns_a_row_abroad():
    from dealfinder.atlas import search as S
    con = store.connect()
    # a venue abroad with an active deal written straight into the store (as rows from before the fix are) and
    # never marked: the coordinates alone keep it off the answer
    _venue(con, "node/syd1", "Lord Gladstone", -33.8935, 151.1951)
    con.commit()
    d = _deal(con, "node/syd1", "$10 schnitzel and a schooner", "https://gladstone.example/specials")
    con.execute("UPDATE deals SET status='active' WHERE deal_id=?", (d,))
    con.commit()
    venues, deals = S._read_graph(-33.8935, 151.1951, 1600)
    assert not venues and not deals
    r = S.search(-33.8935, 151.1951, when="2026-11-24T18:00:00", _now="2026-11-24T18:00:00")
    assert not r.get("deals") and scope.SAY in r.get("hint", ""), r.get("hint")
    # a marked venue inside the US (marked by hand) is not served either
    _venue(con, "node/us9", "Marked Bar", 40.7359, -73.9911)
    con.commit()
    m = _deal(con, "node/us9", "$5 drafts 4-7pm", "https://marked.example/hh")
    scope.ensure_table(con)
    con.execute("INSERT INTO venue_out_of_scope (venue_id, country, marked_at) VALUES ('node/us9', 'US', 'x')")
    con.commit()
    scope.forget_marks()
    venues, deals = S._read_graph(40.7359, -73.9911, 400)
    assert "node/us9" not in {v["venue_id"] for v in venues} and m not in {x["deal_id"] for x in deals}
    con.execute("DELETE FROM venue_out_of_scope WHERE venue_id='node/us9'")
    con.commit()
    scope.forget_marks()
    venues, deals = S._read_graph(40.7359, -73.9911, 400)
    assert m in {x["deal_id"] for x in deals}, "unmarked, in the US: served"


def test_review76_cited_page_kept_no_reactivation_and_undo():
    # (review of #76) a page an in-scope deal cites stays on the refresh; nothing puts a dropped deal back to active
    # (a re-extraction, `refresh-reeval`'s writer.set_status); `--undo` restores the pages and deals exactly
    from dealfinder.atlas import refresh, writer
    con = store.connect()
    _venue(con, "node/win1", "Windsor Grill", 42.31501, -83.0376, "https://shared-group.example/")
    _venue(con, "node/det1", "Detroit Grill", 42.32819, -83.0394, "https://shared-group.example/")
    con.commit()
    w = _deal(con, "node/win1", "$5 wings 4-6pm", "https://shared-group.example/specials")
    con.execute("UPDATE deals SET status='active' WHERE deal_id=?", (w,))
    dt = _deal(con, "node/det1", "$4 drafts 4-6pm", "https://shared-group.example/specials")
    _watch(con, "https://shared-group.example/specials", "node/win1")              # owned by the Windsor venue
    _watch(con, "https://shared-group.example/windsor", "node/win1")
    con.execute("UPDATE page_watch SET needs_extract=1 WHERE url='https://shared-group.example/windsor'")
    con.commit()
    res = scope.drop_non_us(con, apply=True)
    assert res["pages_kept_cited_by_us_deal"] >= 1, res
    pw = {r[0]: (r[1], r[2], r[3]) for r in con.execute("SELECT url, outcome, error, needs_extract FROM page_watch "
                                                        "WHERE url LIKE 'https://shared-group.example/%'")}
    assert pw["https://shared-group.example/specials"][:2] == ("unchanged_hash", None), "cited by a US deal: still read"
    assert pw["https://shared-group.example/windsor"] == ("screened_none", "out_of_scope", 0)
    urls = {p["url"] for p in refresh.targets(con, due_only=False)}
    assert "https://shared-group.example/specials" in urls and "https://shared-group.example/windsor" not in urls
    st = lambda d: con.execute("SELECT status FROM deals WHERE deal_id=?", (d,)).fetchone()[0]  # noqa: E731
    assert st(w) == "expired" and st(dt) == "active"
    assert con.execute("SELECT source FROM deal_change WHERE old_deal_id=? ORDER BY at DESC", (w,)).fetchone()[0] == \
        scope.SOURCE, "retired through the one writer"
    writer.set_status(con, w, "active", source="refresh-reeval", reason="test")
    assert st(w) == "expired", "a restore never re-activates a deal abroad"
    _deal(con, "node/win1", "$5 wings 4-6pm", "https://shared-group.example/specials")
    assert st(w) == "expired", "a re-extraction writes it expired"
    con.commit()
    # undo: nothing tests in the US now, so the default lifts nothing; naming the venue lifts its mark and pages, and
    # its deal stays expired because the venue is still outside the US (the write guards hold)
    assert scope.undo_drop(con)["to_lift"] == 0
    real = scope._tz
    scope._in_us.cache_clear()
    try:
        scope._tz = lambda lat, lon: "America/Detroit"          # as if in_us were corrected for this point
        u = scope.undo_drop(con, apply=False)
        assert u["to_lift"] >= 1 and u["deals_to_restore"] >= 1, u
        u = scope.undo_drop(con, venue_ids=["node/win1"], apply=True)
        assert u["lifted"] == 1 and u["pages_restored"] == 1 and u["deals_restored"] == 1, u
        assert st(w) == "active"
        assert tuple(con.execute("SELECT outcome, error, needs_extract FROM page_watch WHERE url=?",
                                 ("https://shared-group.example/windsor",)).fetchone()) == ("unchanged_hash", None, 1)
        assert "node/win1" not in scope.marked(con)
    finally:
        scope._tz = real
        scope._in_us.cache_clear()
    con.execute("UPDATE deals SET status='expired' WHERE deal_id=?", (w,))
    con.commit()


def test_review76_dry_run_writes_no_row_and_table_in_schema():
    import sqlite3
    con = store.connect()
    assert con.execute("SELECT 1 FROM sqlite_master WHERE name='venue_out_of_scope'").fetchone(), "in store.SCHEMA"
    # an old copy without the table (connect never ran the new schema on it): every reader copes
    p = TMP / "old.db"
    old = sqlite3.connect(p)
    old.execute("CREATE TABLE venues (venue_id TEXT PRIMARY KEY, name TEXT, lat REAL, lon REAL, addr TEXT)")
    old.execute("CREATE TABLE deals (deal_id TEXT, venue_id TEXT, status TEXT, scope TEXT)")
    old.execute("CREATE TABLE page_watch (url TEXT, scope TEXT, owner TEXT, outcome TEXT, error TEXT, needs_extract INT)")
    old.execute("CREATE TABLE evidence (deal_id TEXT, url TEXT)")
    old.execute("INSERT INTO venues VALUES ('node/x', 'Pub', 51.5, -0.12, '')")
    old.commit()
    scope.forget_marks()
    assert scope.marked(old) == frozenset() and not scope.venue_out(old, "nope")
    assert scope.venue_out(old, "node/x"), "abroad by coordinates, no table needed"
    dry = scope.drop_non_us(old, apply=False)
    assert dry["venues_out"] == 1 and dry["to_mark"] == 1
    assert old.execute("SELECT 1 FROM sqlite_master WHERE name='venue_out_of_scope'").fetchone() is None, \
        "a dry run creates nothing"
    assert scope.undo_drop(old)["marked"] == 0
    scope.forget_marks()


def test_review76_ask_abroad_next_to_us_rows_gets_none():
    # Ciudad Juarez, across the river from stored El Paso deals: no rows (not the US ones in the circle), and the answer
    # says why instead of "not checked" or "nothing on the map"
    from dealfinder.atlas import search as S
    con = store.connect()
    # (2026-11-27) the cited page is the venue's own site: a third-party-only local row is not served (own_source.py)
    _venue(con, "node/ep1", "El Paso Cantina", 31.75612, -106.49373, "https://epcantina.example/")
    con.commit()
    _deal(con, "node/ep1", "$3 tacos 3-6pm", "https://epcantina.example/hh")
    con.commit()
    r = S.search(31.74415, -106.48622, when="2026-11-24T16:00:00", _now="2026-11-24T16:00:00")
    assert not r.get("deals") and not r.get("chains") and not r.get("also"), r.get("deals")
    assert r["coverage"]["status"] == "out_of_scope" and r["say"] == scope.SAY and scope.SAY in r["hint"]
    r = S.search(31.75612, -106.49373, when="2026-11-24T16:00:00", _now="2026-11-24T16:00:00")
    assert r["coverage"]["status"] != "out_of_scope" and "50 US states" not in (r.get("hint") or "")
    assert any("tacos" in (d.get("title") or "") for d in r.get("deals") or []), "El Paso itself is served"


def test_review76_screen_skips_venues_abroad():
    from dealfinder.atlas import screen
    con = store.connect()
    _venue(con, "node/scr_us", "SD Bar", 32.7116, -117.16, "https://sdbar.example/")
    _venue(con, "node/scr_mx", "TJ Bar", 32.5265, -117.0236, "https://tjbar.example/")
    con.commit()
    todo, why = screen._pending(con, [{"venue_id": "node/scr_us"}, {"venue_id": "node/scr_mx"}], {}, lambda u: False,
                                refused=set())
    assert [t["venue_id"] for t in todo] == ["node/scr_us"] and why.get("outside_us") == 1, (todo, why)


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
        except Exception as e:  # noqa: BLE001
            failed += 1
            import traceback
            traceback.print_exc()
            print(f"FAIL {name}: {e}")
    print(f"{len(tests) - failed}/{len(tests)} passed" if not only else f"failed {failed}")
    sys.exit(1 if failed else 0)
