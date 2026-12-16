#!/usr/bin/env python3
"""A venue's site that places itself in another town (2026-12-04, board #102; tiers.far_site, atlas/wrong_site.py):
Jersey City's "Barge Inn" had the OSM website of the Barge Inn in Newport, Oregon, and its "$9 house cheeseburger"
was stored and served. Offline: a temp graph, page texts given, nothing fetched; the ZCTA and Census place tables
are the bundled seeds.

  .venv/bin/python tests/atlas/test_wrong_site.py
"""
import _nomodel  # noqa: F401  (first: no test reaches a model)
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TMP = Path(tempfile.mkdtemp(prefix="atlas-wrong-site-"))
os.environ["DEALFINDER_ATLAS_DB"] = str(TMP / "atlas.db")
os.environ["ATLAS_REST_FILE"] = str(TMP / "rests.json")
os.environ["ATLAS_OSM_EXTRACT"] = "0"
os.environ.pop("ATLAS_FAR_SITE", None)
sys.path.insert(0, str(ROOT))

from dealfinder.atlas import lineage, store, tiers as T, wrong_site as W  # noqa: E402

VENUE = {"venue_id": "node/9995781425", "name": "Barge Inn", "addr": "", "amenity": "restaurant",
         "website": "https://bargeinntavern.com/", "lat": 40.7237648, "lon": -74.0489435, "phone": "2015550122"}
URL = "https://bargeinntavern.com/burgers-breakfast-bar-food-newport-oregon"
OREGON = ("burgers in newport, oregon | $9 barge cheeseburger at barge inn 541-555-0120 sunday to thursday 8 am to "
          "10 pm. 358 sw bay blvd , newport, or map directions menu barge cheeseburger $9 the house classic with "
          "american cheese, lettuce, tomato, onion. newport, or 97365 ") + "-" * 400
QUOTE = "barge cheeseburger $9 the house classic with american cheese, lettuce, tomato"
CTX = {"phones": ["2015550122"], "latlon": (VENUE["lat"], VENUE["lon"]), "codes": ["201", "551", "212"],
       "area_zips": []}


def ident(text=OREGON, venue=None, url=URL, **ctx):
    return T.site_identity({**VENUE, **(venue or {})}, [(url, text)], {**CTX, **ctx})


def test_a_site_in_another_state_contradicts_the_venue():
    sig = ident()
    assert (sig["identity"], sig["why"]) == ("contradicts", "far_site"), sig
    whats = [x["what"] for x in sig["far_site"]["far"]]
    assert "zip 97365" in whats and "newport, OR" in whats and all(x["km"] > 3000 for x in sig["far_site"]["far"]), sig
    # the city and state after the street alone are enough (no ZIP printed)
    sig = ident(OREGON.replace("newport, or 97365", ""))
    assert sig["why"] == "far_site" and [x["what"] for x in sig["far_site"]["far"]] == ["newport, OR"], sig
    # judged on it: not served, not even a lead
    ev = [{"url": URL, "quote": QUOTE, "kind": "venue_site", "page_confirmed": 1}]
    tier, why, _ = T.judge({"title": "$9 house cheeseburger", "deal_type": "item_special"}, {"basis": ["menu"]}, ev,
                           VENUE, OREGON, None, "2026-12-04", ident=ident())
    assert tier == "unserved" and "site_contradicts" in why, (tier, why)


def test_anything_placing_the_site_near_the_venue_wins():
    # the venue's own phone or street on the site
    assert ident(OREGON + " call (201) 555-0122")["identity"] == "matches"
    # a place stated near the venue (a Jersey City ZIP, or a Hoboken address)
    assert ident(OREGON + " jersey city, nj 07302")["identity"] != "contradicts"
    assert ident(OREGON + " 12 washington st, hoboken, nj")["identity"] != "contradicts"
    # a phone in an area code of the venue's area
    assert ident(OREGON + " reservations 551-555-0101")["identity"] != "contradicts"
    # a ZIP of the venue's area (even one the ZCTA table does not hold)
    assert ident(OREGON, area_zips=["97365"])["identity"] != "contradicts"
    # a place between NEAR_SITE_KM and FAR_SITE_KM: neither (Philadelphia is ~130 km from Jersey City)
    assert ident(OREGON + " 1 market st, philadelphia, pa")["identity"] != "contradicts"
    # a brand's site naming the venue's town in its location list (or its page address) is a multi-location site
    assert ident(OREGON + " locations: newport | jersey city")["identity"] != "contradicts"
    assert ident(OREGON, url="https://bargeinntavern.com/jersey-city/menu")["identity"] != "contradicts"
    # ... but a town's name used as a dish is no town ("new york strip $24")
    assert ident(OREGON + " new york strip $24 | new york style cheesecake")["why"] == "far_site"
    # one far line alone is not enough (a corporate-office footer; "best in 90210" read as Indiana)
    assert ident("the barge inn | burgers $9 | corporate office 100 main st, dallas, tx 75201" + "-" * 400)["why"] \
        != "far_site"
    assert ident("the barge inn | voted best in 90210 | burgers $9" + "-" * 400)["why"] != "far_site"
    # a "<city>, <ST>" naming one of the venue's own neighbourhoods is not a far town (Hillcrest, San Diego vs the
    # Hillcrest CDP 336 km north)
    sd = {"latlon": (32.7488, -117.1625), "codes": ["619", "858"], "phones": [], "names": ["hillcrest"]}
    assert T.site_identity({**VENUE, "phone": None, "lat": 32.7488, "lon": -117.1625},
                           [("https://x.example/", "3940 4th ave, hillcrest, ca (541) 555-0101" + "-" * 400)],
                           sd)["why"] != "far_site"
    # "newport" alone is a Jersey City neighbourhood too: a name with no state places nothing
    assert ident("the barge inn at newport | burgers $9 | open daily" + "-" * 400)["identity"] != "contradicts"


def test_chains_shared_sites_and_the_switch_are_left_alone():
    # another stored venue lists the same site (a chain's site: the branch rules judge it), or a branded venue
    assert ident(others=[{"venue_id": "node/2", "addr": "1 Main St", "phones": []}])["why"] != "far_site"
    assert ident(venue={"brand_key": "barge-inn"})["why"] != "far_site"
    # no point for the venue: nothing to measure from
    assert ident(latlon=None)["why"] != "far_site"
    os.environ["ATLAS_FAR_SITE"] = "0"
    try:
        sig = ident()
        assert sig["identity"] != "contradicts" and sig.get("far_site"), sig    # (the evidence is still recorded)
    finally:
        os.environ.pop("ATLAS_FAR_SITE", None)


def _put(con, tier="stated"):
    v = VENUE
    con.execute("INSERT OR REPLACE INTO venues (venue_id,name,norm_name,amenity,lat,lon,cell,website,addr,source) "
                "VALUES (?,?,?,?,?,?,?,?,?,'osm')", (v["venue_id"], v["name"], store.norm(v["name"]), v["amenity"],
                                                     v["lat"], v["lon"], store.cell_of(v["lat"], v["lon"]), v["website"],
                                                     v["addr"]))
    con.execute("INSERT OR REPLACE INTO venue_facts VALUES (?,?,?,?,?,?,?)",
                (v["venue_id"], "phone", v["phone"], "osm", "", None, "2026-12-04T00:00:00+00:00"))
    did = store.upsert_deal(con, {"scope": "venue", "venue_id": v["venue_id"], "title": "$9 house cheeseburger",
                                  "deal_type": "item_special", "price": 9.0, "trust": "confirmed"},
                            {"category": ["food"], "basis": ["menu"]},
                            [{"url": URL, "kind": "venue_site", "quote": QUOTE, "page_confirmed": 1}])
    if tier:
        T.write(con, did, tier, ["identity_unknown"], {"identity": "unknown"}, URL, "2026-12-04T23:06:48+00:00")
    con.commit()
    return did


def _reset(con):
    for t in ("deals", "deal_tier", "evidence", "tags", "venue_site_identity", "page_snapshot", "venues", "venue_facts"):
        con.execute(f"DELETE FROM {t}")
    con.commit()


def test_ingest_stores_the_row_unserved_and_flags_the_link():
    con = store.connect()
    _reset(con)
    did = _put(con, tier=None)
    assert T.tier_deal(con, did, OREGON, url=URL) == "unserved"
    con.commit()
    r = con.execute("SELECT tier, reasons FROM deal_tier WHERE deal_id=?", (did,)).fetchone()
    assert tuple(r) == ("unserved", "site_contradicts"), tuple(r)
    # the contradiction is kept although no home / contact page of the site is saved: the website link is flagged
    r = con.execute("SELECT identity, why, site_elsewhere FROM venue_site_identity WHERE venue_id=?",
                    (VENUE["venue_id"],)).fetchone()
    assert tuple(r) == ("contradicts", "far_site", 1), tuple(r)


def test_the_job_dry_run_apply_and_undo():
    con = store.connect()
    _reset(con)
    did = _put(con, tier="stated")
    lineage.put_snapshot(con, OREGON, URL, "2026-12-04T23:06:48+00:00")
    con.commit()
    dump0 = [list(r) for r in con.execute("SELECT * FROM deal_tier ORDER BY deal_id")]
    ident0 = [list(r) for r in con.execute("SELECT * FROM venue_site_identity")]
    p = W.plan(con)
    assert p["served_rows"] == 1 and p["flagged_rows"] == 1 and p["venues"] == 1 and p["sites"] == 1, p
    assert p["rows"][0]["deal_id"] == did and p["rows"][0]["tier"] == "stated", p["rows"]
    # the dry run wrote nothing
    assert [list(r) for r in con.execute("SELECT * FROM deal_tier ORDER BY deal_id")] == dump0
    log = str(TMP / "wrong-site.log")
    got = W.apply(con, p["rows"], log)
    assert got == {"tiers_written": 1, "changed_since_plan": 0, "log": log}, got
    t = T.load(con, [did])[did]
    assert t["tier"] == "unserved" and "site_contradicts" in t["reasons"], t
    assert W.plan(con)["flagged_rows"] == 0           # nothing served from the site any more
    lines = [json.loads(x) for x in open(log)]
    assert [x["kind"] for x in lines] == ["tier"] and lines[0]["before"]["tier"] == "stated", lines
    # no identity row from snapshot text (jobs tiers never stores one either)
    assert con.execute("SELECT COUNT(*) FROM venue_site_identity").fetchone()[0] == len(ident0)
    # ATLAS_FAR_SITE=0 serves it as it was, at once
    os.environ["ATLAS_FAR_SITE"] = "0"
    try:
        t = T.load(con, [did])[did]
        assert t["tier"] == "stated" and "far_site_off" in t["reasons"], t
    finally:
        os.environ.pop("ATLAS_FAR_SITE", None)
    # a `jobs tiers` re-judgment on the same stored page keeps it out
    back = T.backfill(con, fetch=False, snapshots=True, dry_run=True)
    assert back["tiers"] == {"unserved": 1}, back
    got = W.undo(con, log)
    assert got == {"restored": 1, "changed_since": 0}, got
    assert [list(r) for r in con.execute("SELECT * FROM deal_tier ORDER BY deal_id")] == dump0
    assert [list(r) for r in con.execute("SELECT * FROM venue_site_identity")] == ident0
    # a row re-judged between the plan and the lock is left alone
    p = W.plan(con)
    T.write(con, did, "confirmed", [], {}, URL, "2026-12-05T00:00:00+00:00")
    con.commit()
    assert W.apply(con, p["rows"], str(TMP / "ws2.log"))["changed_since_plan"] == 1
    assert T.load(con, [did])[did]["tier"] == "confirmed"
    # an owner decision on the row: never planned
    con.execute("INSERT INTO deal_override (deal_id, status, reason, at) VALUES (?,?,?,?)",
                (did, "unserved", "test", "2026-12-04T00:00:00+00:00"))
    con.commit()
    p = W.plan(con)
    assert p["flagged_rows"] == 0, p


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
