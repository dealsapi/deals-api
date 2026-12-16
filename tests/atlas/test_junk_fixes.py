#!/usr/bin/env python3
"""Junk served after the venue-layer relay and the 12-06 gate (2026-12-06; atlas/junk_fixes.py, layers.apply_overture,
tiers not_a_venue / foreign_brand_site). Board #270: the relay gave a San Diego food truck "Taco Time Food Truck"
tacotimecanada.com (TacoTime, the Canadian chain) and its Canadian promotions were served. Gate 12-06 P315: "Gaslamp
Quarter Association", a district association Overture files as a restaurant, served the district's bars' specials.
Offline: a temp graph, page texts given, nothing fetched.

  .venv/bin/python tests/atlas/test_junk_fixes.py
"""
import _nomodel  # noqa: F401  (first: no test reaches a model)
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TMP = Path(tempfile.mkdtemp(prefix="atlas-junk-fixes-"))
os.environ["DEALFINDER_ATLAS_DB"] = str(TMP / "atlas.db")
os.environ["ATLAS_REST_FILE"] = str(TMP / "rests.json")
os.environ["ATLAS_OSM_EXTRACT"] = "0"
os.environ.pop("ATLAS_NON_VENUE", None)
sys.path.insert(0, str(ROOT))

from dealfinder.atlas import junk_fixes as J, layers as L, lineage, store, tiers as T, venues as V  # noqa: E402

LAT, LON = 32.783235, -117.1720473                     # Linda Vista, San Diego
TRUCK = "node/12594339100"
EDAN = "https://taco-time-food-truck.edan.io/"
CANADA = "http://tacotimecanada.com"
PROMO_URL = "https://tacotimecanada.com/promotions/"
PROMO = ("promotions | tacotime canada promotions | tacotime canada home menu catering locations order now taco "
         "tuesday unlimited $2.25 tacos every tuesday! choose beef or veggie, crispy or soft. get yours online. "
         "burritoful thursday on thursdays: buy one burrito, get the second half price ") + "-" * 400
QUOTE = "taco tuesday unlimited $2.25 tacos every tuesday! choose beef or veggie, crispy or soft"


def _reset(con):
    for t in ("deals", "deal_tier", "evidence", "tags", "venue_site_identity", "page_snapshot", "venues", "venue_facts",
              "venue_tiles", "meta", "deal_override"):
        con.execute(f"DELETE FROM {t}")
    con.commit()


def _venue(con, vid, name, site, lat=LAT, lon=LON, source="osm"):
    con.execute("INSERT OR REPLACE INTO venues (venue_id,name,norm_name,amenity,lat,lon,cell,website,addr,source) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)", (vid, name, store.norm(name), "restaurant", lat, lon,
                                                 store.cell_of(lat, lon), site, "", source))


def _deal(con, vid, title, url, quote, tier="stated", price=2.25, days=(1,)):
    did = store.upsert_deal(con, {"scope": "venue", "venue_id": vid, "title": title, "deal_type": "item_special",
                                  "price": price, "trust": "confirmed", "days": list(days)}, {"category": ["food"], "basis": ["offer"]},
                            [{"url": url, "kind": "venue_site", "quote": quote, "page_confirmed": 1}])
    T.write(con, did, tier, ["identity_unknown"], {"identity": "unknown"}, url, "2026-12-06T20:00:00+00:00")
    return did


def _place(i, name, sites, la=LAT, lo=LON):
    return {"id": f"ov-{i}", "name": name, "lat": la, "lon": lo, "conf": 0.99, "open": True, "cat": "restaurant",
            "sites": sites, "socials": [], "phone": None, "addr": "", "brand": None, "dataset": "BrightQuery:CDLA"}


def test_foreign_brand_host():
    us = {"lat": LAT, "lon": LON}
    assert L.foreign_site(CANADA, {**us, "name": "Taco Time Food Truck"})
    assert L.foreign_site("https://jollibeecanada.com/", {**us, "name": "Jollibee"})
    # the name carries the country word: its own site ("Dabao Singapore", "Canada Steak Burger")
    assert not L.foreign_site("https://dabaosingapore.com", {**us, "name": "Dabao Singapore"})
    assert not L.foreign_site("https://www.canadasteakburger.com", {**us, "name": "Canada Steak Burger"})
    assert not L.foreign_site("https://www.littlehousemalaysiankitchen.com/",
                              {**us, "name": "Little House Malaysian Kitchen"})
    # a host that only contains a country word, the rest not the venue's name (a Portland and a Los Angeles venue)
    assert not L.foreign_site("https://www.saigonsingapore.com/", {**us, "name": "Friendship Kitchen"})
    assert not L.foreign_site("https://mocaustralia.com/", {**us, "name": "Ministry of Coffee"})
    # a US town ending in the word (La Cañada Flintridge), and the word first (a kind of shawarma)
    assert not L.foreign_site("http://hillstreetcafelacanada.com", {"lat": 34.2, "lon": -118.2, "name": "Hill Street Cafe"})
    assert not L.foreign_site("http://dubaishawarmacafe.com", {**us, "name": "Shawarma Spot"})
    # a venue in Canada keeps its Canadian brand site; no name: the host rule is not read
    assert not L.foreign_site("https://www.madocanada.com", {"lat": 43.64, "lon": -79.39, "name": "Mado"})
    assert not L.foreign_site(CANADA, us)
    # the TLD rule as before
    assert L.foreign_site("https://www.pizzaemporium.com.au/", {**us, "name": "Pizza Emporium"})


def test_relay_never_lends_a_foreign_brand_site_and_never_replaces_an_own_site():
    con = store.connect()
    _reset(con)
    t = V.tile_of(LAT, LON)
    _venue(con, TRUCK, "Taco Time Food Truck", EDAN)
    _venue(con, "node/2", "Blue Heron", "https://blueherontavern.com", LAT - 0.004)          # an own site on file
    _venue(con, "node/3", "Theo's", "https://www.facebook.com/theos/", LAT - 0.008)         # a social page on file
    con.execute("INSERT OR REPLACE INTO venue_tiles (tile, status) VALUES (?, 'ok')", (t,))
    con.commit()
    places = [_place(1, "Taco Time", [CANADA]), _place(2, "Blue Heron", ["https://blueheronbar.com/"], LAT - 0.004),
              _place(3, "Theo's", ["http://www.theossandiego.com/"], LAT - 0.008),
              _place(4, "TacoTime", ["https://tacotimecanada.com/"], LAT - 0.012)]
    out = L.apply_overture(con, places, "2026-11-18.0", V.tile_bounds(t), [])
    con.commit()
    site = lambda vid: con.execute("SELECT website FROM venues WHERE venue_id=?", (vid,)).fetchone()[0]
    assert site(TRUCK) == EDAN, "the Canadian chain's site is refused; the page on file stays"
    assert site("node/2") == "https://blueherontavern.com", "an own site on file is never replaced"
    assert site("node/3") == "http://www.theossandiego.com/", "a social page is still replaced by an own site"
    assert out["foreign_refused"] == 2 and out["websites_replaced"] == 1, out
    assert not con.execute("SELECT 1 FROM venues WHERE venue_id='overture/ov-4' AND website IS NOT NULL").fetchone()


def test_relay_refuses_a_replacement_whose_stored_pages_are_far():
    con = store.connect()
    _reset(con)
    t = V.tile_of(40.7237648, -74.0489435)
    _venue(con, "node/9", "Barge Inn", "https://www.facebook.com/bargeinn/", 40.7237648, -74.0489435)
    con.execute("INSERT OR REPLACE INTO venue_tiles (tile, status) VALUES (?, 'ok')", (t,))
    oregon = ("burgers in newport, oregon | $9 barge cheeseburger at barge inn 541-555-0120 358 sw bay blvd , "
              "newport, or map directions newport, or 97365 ") + "-" * 400
    lineage.put_snapshot(con, oregon, "https://bargeinntavern.com/menu", "2026-12-04T23:06:48+00:00")
    con.commit()
    out = L.apply_overture(con, [_place(9, "Barge Inn", ["https://bargeinntavern.com/"], 40.7237648, -74.0489435)],
                           "2026-11-18.0", V.tile_bounds(t), [])
    con.commit()
    assert out["far_refused"] == 1, out
    assert con.execute("SELECT website FROM venues WHERE venue_id='node/9'").fetchone()[0] == \
        "https://www.facebook.com/bargeinn/"


def _swap(con):
    """The state the relay left on 2026-12-06: the truck's website swapped, the two Overture facts, two rows served."""
    _venue(con, TRUCK, "Taco Time Food Truck", CANADA)
    for field, value in (("website", CANADA), ("website_prev", EDAN)):
        con.execute("INSERT OR REPLACE INTO venue_facts VALUES (?,?,?,?,?,?,?)",
                    (TRUCK, field, value, "overture", "2026-11-18.0", "e7fe53dd BrightQuery", "2026-12-06T19:33:52+00:00"))
    # another swap that is right (a Facebook page replaced by the venue's own site)
    _venue(con, "node/3", "Theo's", "http://www.theossandiego.com/", LAT - 0.008)
    for field, value in (("website", "http://www.theossandiego.com/"), ("website_prev", "https://www.facebook.com/theos/")):
        con.execute("INSERT OR REPLACE INTO venue_facts VALUES (?,?,?,?,?,?,?)",
                    ("node/3", field, value, "overture", "2026-11-18.0", "x meta", "2026-12-06T19:33:52+00:00"))
    lineage.put_snapshot(con, PROMO, PROMO_URL, "2026-12-06T21:00:00+00:00")
    a = _deal(con, TRUCK, "$2.25 tacos every Tuesday", PROMO_URL, QUOTE)
    b = _deal(con, TRUCK, "Burritoful Thursday", PROMO_URL, "burritoful thursday on thursdays: buy one burrito",
              price=None, days=(3,))
    con.commit()
    return a, b


def test_relay_swaps_dry_run_apply_and_undo():
    con = store.connect()
    _reset(con)
    a, b = _swap(con)
    dump = lambda q: [list(r) for r in con.execute(q)]
    before = (dump("SELECT * FROM venues ORDER BY venue_id"), dump("SELECT * FROM venue_facts ORDER BY 1,2"),
              dump("SELECT * FROM deal_tier ORDER BY deal_id"), dump("SELECT * FROM venue_site_identity"))
    p = J.plan_swaps(con)
    assert p["swaps"] == 2 and p["wrong"] == 1 and p["served_rows"] == 2, p
    assert p["by_prev"] == {"generated": 1, "social": 1}, p
    r = p["rows"][0]
    assert (r["venue_id"], r["why"], r["prev"]) == (TRUCK, "foreign_site", EDAN) and sorted(r["deal_ids"]) == sorted([a, b])
    log = str(TMP / "relay-swaps.log")
    got = J.apply_swaps(con, p["rows"], log)
    assert got == {"websites_restored": 1, "tiers_written": 2, "changed_since_plan": 0, "identity_not_contradicts": 0}, got
    assert con.execute("SELECT website FROM venues WHERE venue_id=?", (TRUCK,)).fetchone()[0] == EDAN
    assert not con.execute("SELECT 1 FROM venue_facts WHERE venue_id=? AND layer='overture'", (TRUCK,)).fetchone()
    assert con.execute("SELECT website FROM venues WHERE venue_id='node/3'").fetchone()[0] == "http://www.theossandiego.com/"
    for did in (a, b):
        t = T.load(con, [did])[did]
        assert t["tier"] == "unserved" and "site_contradicts" in t["reasons"], t
    idn = con.execute("SELECT identity, why FROM venue_site_identity WHERE venue_id=?", (TRUCK,)).fetchone()
    assert tuple(idn) == ("contradicts", "foreign_brand_site"), tuple(idn)
    assert J.plan_swaps(con)["wrong"] == 0
    # a `jobs tiers` re-judgment on the stored page keeps both out
    back = T.backfill(con, fetch=False, snapshots=True, dry_run=True)
    assert back["tiers"] == {"unserved": 2}, back
    # undo puts every row back
    assert J.undo(con, log) == {"restored": 4, "changed_since": 0}
    after = (dump("SELECT * FROM venues ORDER BY venue_id"), dump("SELECT * FROM venue_facts ORDER BY 1,2"),
             dump("SELECT * FROM deal_tier ORDER BY deal_id"), dump("SELECT * FROM venue_site_identity"))
    assert after == before
    # a website changed between the plan and the lock is left alone; a hand-judged venue is taken only as a swap
    p = J.plan_swaps(con, {"node/3", "node/404"})
    assert p["wrong"] == 2 and {r["why"] for r in p["rows"]} == {"foreign_site", "named"}, p
    con.execute("UPDATE venues SET website='https://tacotimetruck.com' WHERE venue_id=?", (TRUCK,))
    con.commit()
    got = J.apply_swaps(con, [r for r in p["rows"] if r["venue_id"] == TRUCK], str(TMP / "rs2.log"))
    assert got["changed_since_plan"] == 1 and got["websites_restored"] == 0, got


def test_a_repaired_swap_is_not_lent_again_by_the_next_relay():
    con = store.connect()
    _reset(con)
    _swap(con)
    t = V.tile_of(LAT, LON)
    con.execute("INSERT OR REPLACE INTO venue_tiles (tile, status) VALUES (?, 'ok')", (t,))
    con.commit()
    # Theo's own-looking site judged wrong by hand (--venue): no rule refuses it, the stored refusal does
    p = J.plan_swaps(con, {"node/3"})
    log = str(TMP / "rs-relay.log")
    J.apply_swaps(con, p["rows"], log)
    assert con.execute("SELECT website FROM venues WHERE venue_id='node/3'").fetchone()[0] == \
        "https://www.facebook.com/theos/"
    L.undo(con, "overture", V.tile_bounds(t))           # what apply_tile does before re-lending
    con.commit()
    out = L.apply_overture(con, [_place(3, "Theo's", ["http://www.theossandiego.com/"], LAT - 0.008),
                                 _place(1, "Taco Time", [CANADA])], "2026-11-18.0", V.tile_bounds(t), [])
    con.commit()
    site = lambda vid: con.execute("SELECT website FROM venues WHERE venue_id=?", (vid,)).fetchone()[0]
    assert out["matched"] == 2, out
    assert site("node/3") == "https://www.facebook.com/theos/" and site(TRUCK) == EDAN, out
    # undo of the repair drops the refusal too
    assert J.undo(con, log)["changed_since"] == 0
    assert not con.execute("SELECT 1 FROM venue_facts WHERE field='website_refused'").fetchone()


GASLAMP = "overture/880d422f-8025-4d3b-a5a4-5ddb761b3fac"
SPECIALS = "https://gaslamp.org/specials/"
GPAGE = ("specials | gaslamp quarter association happy hour specials in the gaslamp 1/2 off all bar items, "
         "appetizers and quesadillas, daily 3-5pm at a fifth avenue bar $2 tacos and $4 beer ") + "-" * 400


def test_non_venue_names():
    for n in ("Gaslamp Quarter Association", "Downtown San Diego Partnership", "Hillcrest Business Improvement District",
              "Greater Boston Chamber of Commerce", "San Diego Tourism Authority", "Omaha Restaurant Week",
              "San Diego Food + Wine Festival", "Philly Chocolate, Wine & Whiskey Festival",
              "San Diego Tet Festival - VAYA SDTET", "Chicago Food Truck Association", "Visitors Center"):
        assert L.non_venue_org(n), n
    for n in ("Chicken Festival", "Le Festival", "The District Pub & Kitchen", "Downtown Social", "Bureau Bar",
              "Visit Sicily NYC", "Society Billiards + Bar", "Merchants Saloon", "Taco Guild", "Chambers Grill",
              "Main Street Deli", "Tourist Trap Bar", "Jk Food Festival, Inc Dba Sushi Island", None, ""):
        assert not L.non_venue_org(n), n


def test_non_venue_is_never_added_and_never_served():
    con = store.connect()
    _reset(con)
    t = V.tile_of(32.7110, -117.1600)
    con.execute("INSERT OR REPLACE INTO venue_tiles (tile, status) VALUES (?, 'ok')", (t,))
    con.commit()
    out = L.apply_overture(con, [_place(5, "Gaslamp Quarter Association", ["https://gaslamp.org/"], 32.7110, -117.16),
                                 _place(6, "Gaslamp Taqueria", ["https://gaslamptaqueria.com/"], 32.7130, -117.16)],
                           "2026-11-18.0", V.tile_bounds(t), [])
    con.commit()
    assert out["non_venue"] == 1 and out["added"] == 1, out
    # a stored one (added before the rule): its rows are judged unserved, page or none
    _venue(con, GASLAMP, "Gaslamp Quarter Association", "https://gaslamp.org/", 32.7110, -117.16, "overture")
    did = _deal(con, GASLAMP, "1/2 off all bar items, appetizers and quesadillas, daily 3-5pm", SPECIALS,
                "1/2 off all bar items, appetizers and quesadillas, daily 3-5pm")
    con.commit()
    assert T.tier_deal(con, did, GPAGE, url=SPECIALS) == "unserved"
    con.commit()
    t1 = T.load(con, [did])[did]
    assert t1["tier"] == "unserved" and t1["reasons"] == "not_a_venue", t1
    os.environ["ATLAS_NON_VENUE"] = "0"
    try:
        t2 = T.load(con, [did])[did]
        assert t2["tier"] != "unserved" and "non_venue_off" in t2["reasons"], t2
    finally:
        os.environ.pop("ATLAS_NON_VENUE", None)


def test_non_venues_job_dry_run_apply_and_undo():
    con = store.connect()
    _reset(con)
    _venue(con, GASLAMP, "Gaslamp Quarter Association", "https://gaslamp.org/", 32.7110, -117.16, "overture")
    _venue(con, "node/7", "The District Pub & Kitchen", "https://thedistrictpub.com/", 32.7120, -117.16)
    a = _deal(con, GASLAMP, "$2 tacos and $4 beer", SPECIALS, "$2 tacos and $4 beer")
    b = _deal(con, GASLAMP, "1/2 off all bar items", SPECIALS, "1/2 off all bar items", price=None, days=(2,))
    c = _deal(con, "node/7", "$5 burgers Monday", "https://thedistrictpub.com/", "$5 burgers monday", price=5.0)
    con.commit()
    tiers0 = [list(r) for r in con.execute("SELECT * FROM deal_tier ORDER BY deal_id")]
    p = J.plan_non_venues(con)
    assert p["venues"] == 1 and p["served_rows"] == 2 and {r["deal_id"] for r in p["rows"]} == {a, b}, p
    log = str(TMP / "non-venues.log")
    assert J.apply_non_venues(con, p["rows"], log) == {"tiers_written": 2, "changed_since_plan": 0, "log": log}
    assert {T.load(con, [i])[i]["tier"] for i in (a, b)} == {"unserved"}
    assert T.load(con, [c])[c]["tier"] == "stated"
    os.environ["ATLAS_NON_VENUE"] = "0"
    try:
        assert T.load(con, [a])[a]["tier"] == "stated"
    finally:
        os.environ.pop("ATLAS_NON_VENUE", None)
    assert J.plan_non_venues(con)["served_rows"] == 0
    assert J.undo(con, log) == {"restored": 2, "changed_since": 0}
    assert [list(r) for r in con.execute("SELECT * FROM deal_tier ORDER BY deal_id")] == tiers0
    # an owner decision on a row: never planned
    con.execute("INSERT INTO deal_override (deal_id, status, reason, at) VALUES (?,?,?,?)",
                (a, "unserved", "test", "2026-12-06T00:00:00+00:00"))
    con.commit()
    p = J.plan_non_venues(con)
    assert p["owner_skipped"] == 1 and [r["deal_id"] for r in p["rows"]] == [b], p


if __name__ == "__main__":
    tests = [v for k, v in globals().items() if k.startswith("test_") and callable(v)]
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
