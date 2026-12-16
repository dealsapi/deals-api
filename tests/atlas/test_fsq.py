"""Offline tests for the Foursquare OS Places layer (dealfinder/atlas/fsq.py).

No network: the release is a tiny parquet written here with DuckDB, the store a temporary atlas DB.

    .venv/bin/python tests/atlas/test_fsq.py
"""
import _nomodel  # noqa: F401  (review of #81) first: no test reaches a model (tests/atlas/_nomodel.py)
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TMP = Path(tempfile.mkdtemp(prefix="atlas_fsq_"))
os.environ["DEALFINDER_ATLAS_DB"] = str(TMP / "atlas0.db")
os.environ["ATLAS_REST_FILE"] = str(TMP / "rests.json")
os.environ["ATLAS_VENUE_LAYERS"] = "0"
os.environ["ATLAS_MORNING_LOCK"] = str(TMP / ".morning.lock")
os.environ.pop("DEALFINDER_PUBLIC", None)
sys.path.insert(0, str(ROOT))

from dealfinder.atlas import fsq, layers, store, venues as V  # noqa: E402

REL = "2026-11-17"
fsq.FSQ_DIR = TMP / "fsq"
_n = [0]
# San Diego, one map tile around (32.72, -117.16)
TILE = V.tile_of(32.72, -117.16)


def fresh_db(loaded=(TILE,)):
    _n[0] += 1
    store.DB = TMP / f"atlas{_n[0]}.db"
    con = store.connect()
    for t in loaded:
        con.execute("INSERT OR REPLACE INTO venue_tiles VALUES (?,?,?,?,?)", (t, store.now_iso(), 0, "ok", None))
    con.commit()
    return con


def add_venue(con, vid, name, lat, lon, website=None, amenity="bar", phone=None):
    row = {"venue_id": vid, "name": name, "norm_name": name.lower(), "brand_key": None, "amenity": amenity,
           "cuisine": None, "lat": lat, "lon": lon, "cell": store.cell_of(lat, lon), "website": website,
           "opening_hours": None, "addr": "", "source": "osm", "fetched_at": store.now_iso()}
    con.execute(V._INSERT, [row[c] for c in V._COLS])
    if phone:
        con.execute("INSERT INTO venue_facts VALUES (?,?,?,?,?,?,?)", (vid, "phone", phone, "overture", "r", "x",
                                                                       store.now_iso()))
    con.commit()


def rec(pid, name, lat, lon, website=None, phone=None, refreshed="2026-10-01", amenity="bar"):
    return {"id": pid, "name": name, "lat": lat, "lon": lon, "tile": V.tile_of(lat, lon), "amenity": amenity,
            "cats": "[]", "addr": "1 Main St, San Diego, CA 92101", "phone": phone, "website": website,
            "socials": None, "refreshed": refreshed, "created": "2020-01-01"}


def test_category_mapping():
    D = "Dining and Drinking > "
    assert fsq.amenity_of([D + "Bar > Cocktail Bar"]) == "bar"
    assert fsq.amenity_of([D + "Restaurant > Mexican Restaurant"]) == "restaurant"
    assert fsq.amenity_of([D + "Restaurant > Fast Food Restaurant"]) == "fast_food"
    assert fsq.amenity_of([D + "Brewery"]) == "brewery"
    assert fsq.amenity_of([D + "Cafe, Coffee, and Tea House > Coffee Shop"]) == "cafe"
    assert fsq.amenity_of([D + "Bar > Pub"]) == "pub"
    assert fsq.amenity_of([D + "Dessert Shop > Ice Cream Parlor"]) == "ice_cream"
    assert fsq.amenity_of(["Arts and Entertainment > Night Club"]) == "nightclub"
    assert fsq.amenity_of([D + "Food Truck"]) is None
    assert fsq.amenity_of([D + "Bakery"]) is None
    assert fsq.amenity_of(["Dining and Drinking"]) is None              # the bare root names no kind
    assert fsq.amenity_of(["Travel and Transportation > Lodging > Hotel", D + "Bar"]) is None   # primary decides
    assert fsq.amenity_of([D + "Bar > Barbecue"]) == "bar" and fsq.amenity_of([]) is None


def test_matched_venue_gets_website_and_phone_never_a_second_venue():
    con = fresh_db()
    add_venue(con, "node/1", "Harbor Tap", 32.7200, -117.1600)
    out = fsq.apply(con, [rec("f1", "Harbor Tap", 32.7202, -117.1601, "https://harbortap.com/", "6195550101")],
                    REL, V.tile_bounds(TILE))
    con.commit()
    assert out["matched"] == 1 and out["websites"] == 1 and out["phones"] == 1 and out["added"] == 0, out
    v = con.execute("SELECT website FROM venues WHERE venue_id='node/1'").fetchone()
    assert v[0] == "https://harbortap.com/"
    f = con.execute("SELECT layer, release, ref FROM venue_facts WHERE venue_id='node/1' AND field='website'").fetchone()
    assert f["layer"] == "fsq" and f["release"] == REL and f["ref"].startswith("f1 fsq:Apache-2.0")
    # an own site on file is never replaced
    out = fsq.apply(con, [rec("f1b", "Harbor Tap", 32.7202, -117.1601, "https://harbortap-new.com/")], REL,
                    V.tile_bounds(TILE))
    assert out["websites"] == 0
    assert con.execute("SELECT website FROM venues WHERE venue_id='node/1'").fetchone()[0] == "https://harbortap.com/"


def test_website_must_carry_the_name():
    con = fresh_db()
    add_venue(con, "node/1", "Harbor Tap", 32.7200, -117.1600)
    out = fsq.apply(con, [rec("f1", "Harbor Tap", 32.7202, -117.1601, "https://someothersite.com/")], REL,
                    V.tile_bounds(TILE))
    assert out["matched"] == 1 and out["websites"] == 0, out


def test_phone_or_host_match_further_than_the_name_radius():
    con = fresh_db()
    # 120 m apart: beyond MATCH_M (80 m) and TWIN_M, inside PHONE_M; the names resemble ("Harbor Tap" / "Harbor Tap
    # Room") and the phones agree: the same place, no new venue
    add_venue(con, "node/1", "Harbor Tap", 32.7200, -117.1600, phone="6195550101")
    out = fsq.apply(con, [rec("f1", "Harbor Tap Room", 32.7211, -117.1600, None, "6195550101")], REL,
                    V.tile_bounds(TILE))
    assert out["matched_phone"] == 1 and out["added"] == 0, out


def test_new_place_added_with_fact_and_source_then_undone():
    con = fresh_db()
    add_venue(con, "node/1", "Harbor Tap", 32.7200, -117.1600)
    out = fsq.apply(con, [rec("f9", "Blue Door Tavern", 32.7250, -117.1650, "https://bluedoortavern.com/",
                              "6195550199")], REL, V.tile_bounds(TILE))
    con.commit()
    assert out["added"] == 1 and out["added_with_site"] == 1, out
    v = con.execute("SELECT * FROM venues WHERE venue_id='fsq/f9'").fetchone()
    assert v["source"] == "fsq" and v["website"] == "https://bluedoortavern.com/" and v["amenity"] == "bar"
    assert v["h3"]
    facts = {r[0]: r[1] for r in con.execute("SELECT field, layer FROM venue_facts WHERE venue_id='fsq/f9'")}
    assert facts == {"added": "fsq", "phone": "fsq"}, facts
    # its website waits for the site check (layers.UNCHECKED_SQL covers layer fsq)
    n = con.execute(f"SELECT COUNT(*) FROM venues WHERE venue_id='fsq/f9' AND {layers.UNCHECKED_SQL}").fetchone()[0]
    assert n == 1
    r = layers.undo(con, "fsq")
    con.commit()
    assert r["venues_removed"] == 1
    assert con.execute("SELECT COUNT(*) FROM venues WHERE venue_id='fsq/f9'").fetchone()[0] == 0
    assert con.execute("SELECT COUNT(*) FROM venue_facts WHERE layer='fsq'").fetchone()[0] == 0


def test_gates_for_new_places():
    con = fresh_db()
    add_venue(con, "node/1", "Harbor Tap", 32.7200, -117.1600, website="https://harbortap.com/")
    far_tile = (33.5, -117.5)
    recs = [
        rec("d1", "Harbor Tap Bar & Grill", 32.7205, -117.1605, "https://other.com/", None),  # resembles: matched
        rec("d2", "Harbortap Kitchen", 32.7204, -117.1604, "https://harbortap.com/kitchen", None),  # same host
        rec("d3", "Harbor Lounge", 32.7209, -117.1600, "https://harborlounge.com/", None),          # resembles at 100 m: dup
        rec("s1", "Old Place Bar", 32.7230, -117.1630, "https://oldplacebar.com/", None, refreshed="2024-06-01"),
        rec("c1", "Nobody Knows Bar", 32.7240, -117.1640, None, None),                        # no site, no phone
        rec("o1", "Gaslamp Quarter Association", 32.7215, -117.1690, "https://gaslamp.org/", None),
        rec("u1", "Faraway Bar", far_tile[0], far_tile[1], "https://farawaybar.com/", None),  # unloaded tile
        rec("p1", "Phone Only Cafe", 32.7260, -117.1660, None, "6195550123", amenity="cafe"),
    ]
    box = (32.70, -117.20, 33.6, -117.10)
    out = fsq.apply(con, recs, REL, box)
    con.commit()
    # d2 shares the venue's site host and resembles it: matched (no second venue); d3 resembles it at 100 m: dup
    assert out["matched"] == 2 and out["matched_phone"] == 1 and out["dup_skipped"] == 1, out
    assert out["stale"] == 1 and out["no_contact"] == 1 and out["non_venue"] == 1 and out["unloaded_tile"] == 1, out
    # a phone-only place is counted, never added (2026-12-15)
    assert out["added"] == 0 and out["no_site"] == 1, out
    assert con.execute("SELECT COUNT(*) FROM venues WHERE source='fsq'").fetchone()[0] == 0


def test_same_street_address_or_contained_host_is_not_a_new_venue():
    con = fresh_db()
    row = {"venue_id": "node/7", "name": "Lilia Comedor", "norm_name": "lilia comedor", "brand_key": None,
           "amenity": "restaurant", "cuisine": None, "lat": 32.7200, "lon": -117.1600, "cell": store.cell_of(32.72, -117.16),
           "website": "https://ordershinmyungbbq.com/", "opening_hours": None, "addr": "422 NW 8th Ave, Portland",
           "source": "osm", "fetched_at": store.now_iso()}
    con.execute(V._INSERT, [row[c] for c in V._COLS])
    a = rec("a1", "Casa Tolteca", 32.7201, -117.1601, "https://toltecapdx.com/")
    a["addr"] = "422 NW 8th Ave, Portland, OR 97209"                     # the same street address: a successor
    b = rec("b1", "Shin Myung Gwan", 32.7203, -117.1603, "https://shinmyungbbq.com/")    # host inside the venue's
    b["addr"] = "430 NW 8th Ave, Portland"
    c = rec("c1", "Skyland Ale Works", 32.7202, -117.1602, "https://skylandaleworks.com/")
    c["addr"] = "422 NW 8th Ave Ste C, Portland"                          # another unit... of an address with none:
    d = rec("d1", "Taco Stand Nine", 32.7204, -117.1604, "https://tacostandnine.com/")
    d["addr"] = "426 NW 8th Ave, Portland"                                # next door: its own place
    out = fsq.apply(con, [a, b, c, d], REL, V.tile_bounds(TILE))
    assert out["same_address"] == 3 and out["added"] == 1, out           # ...still the same address (no unit known)
    assert con.execute("SELECT venue_id FROM venues WHERE source='fsq'").fetchall()[0][0] == "fsq/d1"
    assert fsq.addr_key("109 N Maple St Ste C, Corona") == ("109 maple", "c")
    assert not fsq._same_address(fsq.addr_key("109 N Maple St Ste C"), fsq.addr_key("109 Maple Street Suite D"))
    assert fsq.addr_key("Main St") is None


def test_extract_filters_country_closed_category_and_age():
    import duckdb
    d = fsq.FSQ_DIR / REL
    d.mkdir(parents=True, exist_ok=True)
    db = duckdb.connect()
    db.execute("CREATE TABLE c (category_id VARCHAR, category_name VARCHAR, category_label VARCHAR)")
    db.execute("INSERT INTO c VALUES ('bar1','Cocktail Bar','Dining and Drinking > Bar > Cocktail Bar'),"
               "('rest1','Pizzeria','Dining and Drinking > Restaurant > Pizzeria'),"
               "('truck','Food Truck','Dining and Drinking > Food Truck'),"
               "('gym','Gym','Sports and Recreation > Gym')")
    db.execute(f"COPY c TO '{d / 'categories.parquet'}' (FORMAT parquet)")
    db.execute("""CREATE TABLE p AS SELECT * FROM (VALUES
        ('a','Bar A',32.72,-117.16,'1 A St','San Diego','CA','92101','(619) 555-0101','http://bara.com','US',NULL,
         DATE '2026-10-01', DATE '2020-01-01', ['bar1'], NULL, NULL, NULL),
        ('b','Closed B',32.72,-117.16,NULL,NULL,NULL,NULL,NULL,NULL,'US',DATE '2026-01-01',
         DATE '2026-10-01', DATE '2020-01-01', ['bar1'], NULL, NULL, NULL),
        ('c','Pizza C',32.73,-117.15,NULL,NULL,NULL,NULL,NULL,NULL,'CA',NULL,
         DATE '2026-10-01', DATE '2020-01-01', ['rest1'], NULL, NULL, NULL),
        ('d','Truck D',32.73,-117.15,NULL,NULL,NULL,NULL,NULL,NULL,'US',NULL,
         DATE '2026-10-01', DATE '2020-01-01', ['truck'], NULL, NULL, NULL),
        ('e','Gym E',32.73,-117.15,NULL,NULL,NULL,NULL,NULL,NULL,'US',NULL,
         DATE '2026-10-01', DATE '2020-01-01', ['gym'], NULL, NULL, NULL),
        ('f','Old Pizza F',32.73,-117.15,NULL,NULL,NULL,NULL,NULL,NULL,'US',NULL,
         DATE '2023-01-01', DATE '2020-01-01', ['rest1'], NULL, NULL, NULL),
        ('g','Pizza G',32.74,-117.15,NULL,NULL,NULL,NULL,NULL,NULL,'US',NULL,
         DATE '2026-09-01', DATE '2020-01-01', ['rest1'], 'pizzag', 'pizzag_ig', NULL),
        ('h','Gym H with a bar',32.73,-117.15,NULL,NULL,NULL,NULL,NULL,NULL,'US',NULL,
         DATE '2026-10-01', DATE '2020-01-01', ['gym', 'bar1'], NULL, NULL, NULL),
        ('i','Flagged Bar I',32.73,-117.15,NULL,NULL,NULL,NULL,NULL,NULL,'US',NULL,
         DATE '2026-10-01', DATE '2020-01-01', ['bar1'], NULL, NULL, NULL)
        ) t(fsq_place_id, name, latitude, longitude, address, locality, region, postcode, tel, website, country,
            date_closed, date_refreshed, date_created, fsq_category_ids, facebook_id, instagram, twitter)""")
    db.execute("ALTER TABLE p ADD COLUMN unresolved_flags VARCHAR[]")
    db.execute("UPDATE p SET unresolved_flags = ['closed'] WHERE fsq_place_id = 'i'")
    db.execute(f"COPY p TO '{d / 'places_000000.parquet'}' (FORMAT parquet)")
    info = fsq.extract(REL, log=lambda *_: None)
    assert info["kept"] == 2, info
    fsq._EXTRACT_CON.clear()
    got = {r["id"]: r for r in fsq.places(REL, V.tile_of(32.72, -117.16)) + fsq.places(REL, V.tile_of(32.74, -117.15))}
    assert set(got) == {"a", "g"}, got
    assert got["a"]["amenity"] == "bar" and got["a"]["phone"] == "6195550101" and got["a"]["website"] == "http://bara.com"
    assert got["a"]["addr"] == "1 A St, San Diego, CA 92101"
    assert got["g"]["amenity"] == "restaurant" and "instagram.com/pizzag_ig" in got["g"]["socials"]
    assert fsq.latest_local() == REL
    c = fsq.us_counts(REL)
    assert c["places"] == 2 and c["with_website"] == 1


def test_backfill_over_loaded_tiles_and_dry_run():
    test_extract_filters_country_closed_category_and_age()     # the fixture extract
    fsq._EXTRACT_CON.clear()
    con = fresh_db(loaded=(V.tile_of(32.72, -117.16), V.tile_of(32.74, -117.15)))
    r = fsq.backfill(con, release=REL, dry_run=True, log=lambda *_: None)
    # Bar A has a website; Pizza G has only social pages (no own site, no phone): not a venue of its own
    assert r["tiles"] == 2 and r["added"] == 1 and r["no_contact"] == 1, r
    assert con.execute("SELECT COUNT(*) FROM venues WHERE source='fsq'").fetchone()[0] == 0     # rolled back
    r = fsq.backfill(con, release=REL, log=lambda *_: None)
    assert r["added"] == 1
    # a second run replaces the first (undo, then apply): still one
    r = fsq.backfill(con, release=REL, log=lambda *_: None)
    assert r["added"] == 1 and r["venues_removed"] == 1, r
    assert con.execute("SELECT COUNT(*) FROM venues WHERE source='fsq'").fetchone()[0] == 1



def test_site_finder_pins_survive_a_tile_rerun():
    """(2026-12-14, review of #256) A venue the layer added (no deal on it) whose stale site the site finder replaced
    and renamed: the next replace_tile takes it back and re-adds it with the stale site and old name, and the finder's
    pins are put back in the same transaction (apply_tile and backfill both run replace_tile)."""
    from dealfinder.atlas import site_finder as F
    _fixture_extract()
    con = fresh_db(loaded=(V.tile_of(32.72, -117.16), V.tile_of(32.74, -117.15)))
    fsq.backfill(con, release=REL, log=lambda *_: None)
    old = con.execute("SELECT website FROM venues WHERE venue_id='fsq/a'").fetchone()[0]
    F.apply(con, [{"venue_id": "fsq/a", "old": old or "", "url": "https://bar-a-new.com/", "method": "guess:rebrand",
                   "evidence": "street", "ref": "x", "status": 200, "new_name": "Bar A Reborn"}])
    for _ in range(2):          # every rerun, not just the first
        fsq.backfill(con, release=REL, log=lambda *_: None)
        assert tuple(con.execute("SELECT name, website FROM venues WHERE venue_id='fsq/a'").fetchone()) == \
            ("Bar A Reborn", "https://bar-a-new.com/")

def test_audit_sample_and_score_without_a_model():
    con = fresh_db()
    add_venue(con, "node/1", "Harbor Tap", 32.7200, -117.1600)
    fsq.apply(con, [rec("n1", "Blue Door Tavern", 32.7250, -117.1650, "https://bluedoortavern.com/", "6195550199")],
              REL, V.tile_bounds(TILE))
    con.commit()
    smp = fsq.audit_sample(con, n=5)
    (it,) = [i for i in smp["items"] if i["kind"] == "added"]
    assert it["venue_id"] == "fsq/n1" and "Blue Door Tavern" in it["new"] and it["near_ids"] == [], it
    # the reader is never told the layer's verdict
    assert "fsq" not in it["new"].lower() and "added" not in it["new"].lower()
    read = [{"kind": "added", "verdict": {"same_as": "none"}}, {"kind": "added", "verdict": {"same_as": "2"}},
            {"kind": "added", "verdict": {"same_as": "unclear"}}, {"kind": "added", "verdict": None},
            {"kind": "lent", "verdict": {"same": "yes"}}, {"kind": "lent", "verdict": {"same": "no"}}]
    sc = fsq.audit_score(read)
    assert sc["added_read"] == 3 and sc["added_distinct"] == 1 and sc["added_precision_pct"][0] == 50.0, sc
    assert sc["lent_same"] == 1 and sc["lent_precision_pct"][0] == 50.0, sc


def _fixture_extract():
    fsq._EXTRACT_CON.clear()
    if not fsq.extract_path(REL).exists():
        test_extract_filters_country_closed_category_and_age()
    fsq._EXTRACT_CON.clear()


def test_layers_apply_tile_runs_the_layer_when_on():
    _fixture_extract()
    t = V.tile_of(32.72, -117.16)
    con = fresh_db(loaded=(t,))
    empty = TMP / "overture-empty.geojsonseq"
    empty.write_text("")
    was = (layers.FSQ_AUTO, layers.overture_food, layers._in_nyc)
    try:
        layers.overture_food, layers._in_nyc = (lambda box: (empty, "2026-10-21.0")), (lambda box: False)
        layers.FSQ_AUTO = True
        r = layers.apply_tile(con, t)
        assert r["fsq"]["added"] == 1, r
        r = layers.apply_tile(con, t)                     # a refresh of the tile replaces, never duplicates
        assert r["fsq"]["added"] == 1 and r["fsq"]["venues_removed"] == 1, r
        assert con.execute("SELECT COUNT(*) FROM venues WHERE source='fsq'").fetchone()[0] == 1
        layers.FSQ_AUTO = False
        assert "fsq" not in layers.apply_tile(con, t)
    finally:
        layers.FSQ_AUTO, layers.overture_food, layers._in_nyc = was


def test_undo_restores_lent_websites_cleans_orphans_and_recounts_brands():
    from dealfinder.atlas import watch
    con = fresh_db()
    add_venue(con, "node/1", "Harbor Tap", 32.7200, -117.1600, website="https://instagram.com/harbortap")
    add_venue(con, "node/2", "Quiet Cafe", 32.7230, -117.1630, amenity="cafe")
    fsq.apply(con, [rec("l1", "Harbor Tap", 32.7201, -117.1601, "https://harbortap.com/", "6195550101"),
                    rec("l2", "Quiet Cafe", 32.7231, -117.1631, "https://quietcafe.com/", None, amenity="cafe"),
                    rec("n1", "Blue Door Tavern", 32.7250, -117.1650, "https://bluedoortavern.com/")],
              REL, V.tile_bounds(TILE))
    con.commit()
    assert con.execute("SELECT website FROM venues WHERE venue_id='node/1'").fetchone()[0] == "https://harbortap.com/"
    # the new venue gets screened and site-checked
    watch.save(con, "https://bluedoortavern.com/", "venue", "fsq/n1", "screened_none",
               {"checked_at": store.now_iso(), "status": 200, "error": "no_offers"}, None)
    con.execute("INSERT INTO venue_facts VALUES ('fsq/n1','site_check','ok','sitecheck','https://bluedoortavern.com/',"
                "NULL,?)", (store.now_iso(),))
    bk = con.execute("SELECT brand_key FROM venues WHERE venue_id='fsq/n1'").fetchone()[0]
    con.commit()
    r = fsq.undo_all(con)
    assert r["venues_removed"] == 1 and r["websites_removed"] == 2 and r["orphan_rows"] >= 2, r
    assert con.execute("SELECT website FROM venues WHERE venue_id='node/1'").fetchone()[0] == \
        "https://instagram.com/harbortap"                            # the social page it replaced comes back
    assert con.execute("SELECT website FROM venues WHERE venue_id='node/2'").fetchone()[0] is None
    assert con.execute("SELECT COUNT(*) FROM venue_facts WHERE layer='fsq' OR venue_id='fsq/n1'").fetchone()[0] == 0
    assert con.execute("SELECT COUNT(*) FROM page_watch WHERE owner='fsq/n1'").fetchone()[0] == 0
    if bk:
        assert (con.execute("SELECT n_venues FROM brands WHERE brand_key=?", (bk,)).fetchone() or [0])[0] == 0


def test_rerun_replaces_tile_by_tile_and_keeps_a_venue_a_deal_hangs_on():
    _fixture_extract()
    t1, t2 = V.tile_of(32.72, -117.16), V.tile_of(32.74, -117.15)
    con = fresh_db(loaded=(t1, t2))
    fsq.backfill(con, release=REL, log=lambda *_: None)
    con.execute("INSERT INTO deals (deal_id, scope, venue_id, title, trust, status) VALUES "
                "('d1','venue','fsq/a','t','stated','active')")
    con.execute("UPDATE venues SET name='Bar A (renamed by hand)' WHERE venue_id='fsq/a'")
    con.commit()
    r = fsq.replace_tile(con, t1, REL)
    # the venue a deal hangs on is not deleted and not overwritten by the re-insert
    assert r["venues_removed"] == 0 and r["added"] == 0, r
    assert con.execute("SELECT name FROM venues WHERE venue_id='fsq/a'").fetchone()[0] == "Bar A (renamed by hand)"
    assert con.execute("SELECT COUNT(*) FROM venue_facts WHERE venue_id='fsq/a' AND field='added'").fetchone()[0] == 1


def test_cli_lock_named_backup_and_read_only_dry_run():
    import argparse
    from dealfinder.atlas import onboard
    _fixture_extract()
    con = fresh_db(loaded=(V.tile_of(32.72, -117.16),))
    con.close()
    store._local.con = None
    ns = argparse.Namespace(action="backfill", release=REL, dry_run=True, no_backup=False, n=100, seed=1, out=None)
    assert fsq.cli(ns) == 0
    c = store.connect()
    assert c.execute("SELECT COUNT(*) FROM venues WHERE source='fsq'").fetchone()[0] == 0     # dry run wrote nothing
    assert not (store.DB.parent / "backups").exists() or not list((store.DB.parent / "backups").glob("atlas-pre-fsq-*"))
    # another job holds the lock: busy, nothing written, no backup
    onboard.LOCK.mkdir(parents=True, exist_ok=True)
    (onboard.LOCK / "pid").write_text(str(os.getppid()))
    try:
        ns.dry_run = False
        assert fsq.cli(ns) == 0
        assert c.execute("SELECT COUNT(*) FROM venues WHERE source='fsq'").fetchone()[0] == 0
    finally:
        import shutil
        shutil.rmtree(onboard.LOCK, ignore_errors=True)
    assert fsq.cli(ns) == 0
    assert c.execute("SELECT COUNT(*) FROM venues WHERE source='fsq'").fetchone()[0] == 1
    (b,) = list((store.DB.parent / "backups").glob("atlas-pre-fsq-*.db"))
    from dealfinder.atlas import jobs
    assert not jobs._BACKUP_NAME.match(b.stem)          # never matched by backup_db's rotation
    assert not onboard.LOCK.exists()                    # the lock was released


def test_token_never_in_a_log_line():
    os.environ["HF_TOKEN"] = "hf_secret_for_test"
    try:
        assert fsq._auth() == {"Authorization": "Bearer hf_secret_for_test"}
        src = Path(fsq.__file__).read_text()
        assert "log(f" not in src.split("def _auth")[1].split("def releases")[0]
    finally:
        os.environ.pop("HF_TOKEN")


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
