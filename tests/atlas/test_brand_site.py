#!/usr/bin/env python3
"""A brand's own site that names a sibling branch (2026-12-06, board #226; tier rule v11: tiers.classify
'sibling_site', tiers.sibling_page, atlas/brand_site.py). Dirty Birds' specials page (five San Diego locations in its
menu, the Pacific Beach phone in its footer) was `site_contradicts` / `other_venue` for the Ocean Beach and Liberty
Station records: the "other venue" was a branch of the same business. Offline: a temp graph, page texts given,
nothing fetched.

  .venv/bin/python tests/atlas/test_brand_site.py
"""
import _nomodel  # noqa: F401  (first: no test reaches a model)
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TMP = Path(tempfile.mkdtemp(prefix="atlas-brand-site-"))
os.environ["DEALFINDER_ATLAS_DB"] = str(TMP / "atlas.db")
os.environ["ATLAS_REST_FILE"] = str(TMP / "rests.json")
os.environ["ATLAS_OSM_EXTRACT"] = "0"
os.environ.pop("ATLAS_BRAND_SITE", None)
sys.path.insert(0, str(ROOT))

from dealfinder.atlas import brand_site as B, lineage, store, tiers as T  # noqa: E402

OB = {"venue_id": "node/1", "name": "Wing Shack Ocean Beach", "addr": "1929 Cable St, San Diego, CA 92107",
      "amenity": "bar", "website": "https://wingshack.example/", "lat": 32.7475, "lon": -117.2500, "phone": "6195550101"}
PB = {"venue_id": "node/2", "name": "Wing Shack", "addr": "4656 Mission Blvd, San Diego, CA 92109", "amenity": "bar",
      "website": "https://wingshack.example/", "lat": 32.7990, "lon": -117.2560, "phone": "8585550122"}
TAQ = {"venue_id": "node/3", "name": "Taqueria Lupita", "addr": "4656 Mission Blvd, San Diego, CA 92109",
       "amenity": "restaurant", "website": "https://wingshack.example/", "lat": 32.7990, "lon": -117.2560,
       "phone": "8585550122"}
URL = "https://wingshack.example/specials"
QUOTE = "happy hour monday - friday 3pm - 6pm: 1/2 off traditional wings, $5 drafts"
BRAND = ("wing shack specials | locations: ocean beach pacific beach college area | happy hour monday - friday 3pm - "
         "6pm: 1/2 off traditional wings, $5 drafts | our daily specials monday all you can eat wings $31 ") + "-" * 400
FOOT = " | wing shack (858) 555-0122"                       # the Pacific Beach phone, on the site's home page
HOME = ("https://wingshack.example/", "wing shack | best wings in san diego | order online" + FOOT + "-" * 400)
HH = {"title": "Half-off wings and $5 drafts, Mon-Fri 3-6pm", "deal_type": "happy_hour", "days": [0, 1, 2, 3, 4],
      "start_time": "15:00", "end_time": "18:00"}
EV = [{"url": URL, "quote": QUOTE, "kind": "venue_site", "page_confirmed": 1}]


def other(v, same):
    return {"venue_id": v["venue_id"], "addr": v["addr"], "phones": T.phones_of(v["phone"]), "name": v["name"],
            "same": same}


def ident(pages, others, venue=OB):
    return T.site_identity(venue, pages, {"phones": T.phones_of(venue["phone"]), "others": others})


def judge(text, sig, bctx):
    return T.judge(HH, {"basis": ["time_limited"]}, EV, OB, text, "brand_key", "2026-12-06", ident=sig, bctx=bctx)


def test_same_brand_is_the_brand_key_or_the_name():
    assert T.same_brand(OB, PB) and T.same_brand(PB, OB)
    assert T.same_brand({"name": "A", "brand_key": "wing shack"}, {"name": "B", "brand_key": "wing shack"})
    assert not T.same_brand(OB, TAQ) and not T.same_brand(OB, {}) and not T.same_brand({}, {})


def test_a_sibling_branch_on_the_site_is_not_another_business():
    pages = [(URL, BRAND), HOME]
    sig = ident(pages, [other(PB, True)])
    assert (sig["identity"], sig["why"], sig["other_same"]) == ("multi_location", "sibling_site", True), sig
    # another business's contact on the site still contradicts, alone or beside a sibling's
    sig2 = ident(pages, [other(TAQ, False)])
    assert (sig2["identity"], sig2["why"]) == ("contradicts", "other_venue"), sig2
    sig3 = ident(pages, [other(PB, True), other(TAQ, False)])
    assert (sig3["identity"], sig3["why"], sig3["other_venue"]) == ("contradicts", "other_venue", "node/3"), sig3
    # a record stored before the rule (no `same`) is another venue, as before
    sig4 = ident(pages, [{"venue_id": "node/2", "addr": PB["addr"], "phones": T.phones_of(PB["phone"])}])
    assert sig4["why"] == "other_venue", sig4
    # the switch
    os.environ["ATLAS_BRAND_SITE"] = "0"
    try:
        assert ident(pages, [other(PB, True)])["why"] == "other_venue"
    finally:
        os.environ.pop("ATLAS_BRAND_SITE", None)


def test_the_cited_page_decides():
    others = [other(PB, True)]
    bctx = {"own": {"ocean beach", "san diego"}, "area": {"ocean beach", "point loma"}, "cities": {"san diego", "boise"},
            "metros": {"san diego"}, "others": others}
    sig = ident([(URL, BRAND), HOME], others)
    # a page tied to no one place: served, as stated (never confirmed: the page does not name this branch's contact)
    tier, why, f = judge(BRAND, sig, bctx)
    assert tier == "stated" and f["identity_why"] == "sibling_site" and not f.get("sibling_page"), (tier, why, f)
    assert f["without_brand_site"] == ["unserved", ["site_contradicts"]]
    # the sibling's phone on the cited page itself: that branch's page
    tier, why, f = judge(BRAND + FOOT, ident([(URL, BRAND + FOOT)], others), bctx)
    assert tier == "unserved" and why == ["sibling_branch_page"] and f["sibling_page"] == "contact", (tier, why, f)
    # one located address on the page that is not the venue's
    one = BRAND + " visit us: 77 garnet ave, san diego, ca 92109 "
    assert T.sibling_page(one, URL, OB, bctx) == "one_address"
    # the page sits under another city's path; a path naming one of the venue's own places is its own
    assert T.sibling_page(BRAND, "https://wingshack.example/menus/boise", OB, bctx) == "url:boise"
    assert T.sibling_page(BRAND, "https://wingshack.example/ocean-beach/specials", OB, bctx) is None
    assert T.url_other_city("https://wingshack.example/san-diego/boise-fries", bctx) is None
    # (review) a town's name as a dish or a drink is no branch; a branch path's slug is one at any length; a path
    # word that is also a town ("union", "orange") is not
    cities = {**bctx, "cities": {"san diego", "boise", "buffalo", "boston", "manhattan", "mesa", "union", "denver"}}
    for path in ("/menu/buffalo-wings", "/boston-cream-pie", "/drinks/manhattan", "/blog/denver-omelet",
                 "/specials/union", "/menu/mesa-salad"):
        assert T.url_other_city("https://wingshack.example" + path, cities) is None, path
    assert T.url_other_city("https://wingshack.example/locations/mesa/menu", cities) == "mesa"
    assert T.url_other_city("https://wingshack.example/menus/buffalo", cities) == "buffalo"
    # another business's contact on the cited page of a sibling_site: held as well
    assert T.sibling_page(BRAND + " (858) 555-0122", URL, OB, {**bctx, "others": [other(TAQ, False)]}) == "contact"
    # the venue's own street on the cited page: its page, whatever else
    own = BRAND + " 1929 cable st, san diego, ca 92107 " + FOOT
    tier, why, f = judge(own, ident([(URL, own)], others), bctx)
    assert tier != "unserved" and f["identity_why"] == "shared_site" and "sibling_page" not in f, (tier, why, f)


def _venue(con, v):
    con.execute("INSERT OR REPLACE INTO venues (venue_id,name,norm_name,amenity,lat,lon,cell,website,addr,source) "
                "VALUES (?,?,?,?,?,?,?,?,?,'osm')", (v["venue_id"], v["name"], store.norm(v["name"]), v["amenity"],
                                                     v["lat"], v["lon"], store.cell_of(v["lat"], v["lon"]), v["website"],
                                                     v["addr"]))
    con.execute("INSERT OR REPLACE INTO venue_facts VALUES (?,?,?,?,?,?,?)",
                (v["venue_id"], "phone", v["phone"], "osm", "", None, "2026-12-06T00:00:00+00:00"))


def _deal(con, v, url=URL, title="Half-off wings and $5 drafts, Mon-Fri 3-6pm", days=(0, 1, 2, 3, 4)):
    did = store.upsert_deal(con, {"scope": "venue", "venue_id": v["venue_id"], "title": title,
                                  "deal_type": "happy_hour", "days": list(days), "start_time": "15:00",
                                  "end_time": "18:00", "trust": "confirmed"},
                            {"category": ["drinks"], "basis": ["time_limited"]},
                            [{"url": url, "kind": "venue_site", "quote": QUOTE, "page_confirmed": 1}])
    # as stored before the rule: the site's identity `other_venue`, the row unserved for it
    T.write(con, did, "unserved", ["site_contradicts"], {"identity": "contradicts", "identity_why": "other_venue"},
            url, "2026-12-05T18:00:00+00:00")
    return did


def _stored_identity(con, other):
    """The (venue, site) identity as a read before the rule stored it: another venue's contact, whose branch unsaid."""
    con.execute("INSERT OR REPLACE INTO venue_site_identity (venue_id, site, identity, why, site_elsewhere, detail, at)"
                " VALUES (?,?,?,?,?,?,?)",
                (OB["venue_id"], "wingshack.example", "contradicts", "other_venue", 1,
                 json.dumps({"identity": "contradicts", "why": "other_venue", "other_venue": other["venue_id"],
                             "matched": [], "site_addrs": 0, "several_zips": False, "shared_with": 1, "pages": 2}),
                 "2026-11-25T00:00:00+00:00"))
    con.commit()


def _reset(con):
    for t in ("deals", "deal_tier", "evidence", "tags", "venue_site_identity", "page_snapshot", "venues", "venue_facts",
              "site_page", "deal_override"):
        con.execute(f"DELETE FROM {t}")
    con.commit()


def _dump(con):
    return ([list(r) for r in con.execute("SELECT * FROM deal_tier ORDER BY deal_id")],
            [list(r) for r in con.execute("SELECT * FROM venue_site_identity ORDER BY venue_id, site")])


def test_the_job_dry_run_apply_switch_and_undo():
    con = store.connect()
    _reset(con)
    _venue(con, OB)
    _venue(con, PB)
    did = _deal(con, OB)                                                   # the brand page: released
    # the same page cited under another spelling (read from the same snapshot), Mon-Thu stored for a Mon-Fri line:
    # nothing names this branch and the row's own line does not state its schedule, so it stays out
    did_http = _deal(con, OB, url="http://www.wingshack.example/specials", title="Half-off wings (http)", days=(0, 1, 2, 3))
    pb_page = "https://wingshack.example/pacific-beach-specials"
    did_pb = _deal(con, OB, url=pb_page, title="Half-off wings at the beach", days=(0, 1, 2))   # the sibling's own page
    _stored_identity(con, PB)
    lineage.put_snapshot(con, BRAND, "https://www.wingshack.example/specials", "2026-12-05T18:00:00+00:00")
    lineage.put_snapshot(con, BRAND, URL, "2026-12-05T18:00:00+00:00")
    lineage.put_snapshot(con, BRAND + FOOT, pb_page, "2026-12-05T18:00:00+00:00")
    lineage.put_snapshot(con, HOME[1], HOME[0], "2026-12-05T18:00:00+00:00")
    con.commit()
    dump0 = _dump(con)
    p = B.plan(con)
    assert p["class_rows"] == 3 and p["released"] == 1 and p["released_venues"] == 1 and not p["no_page"], \
        {k: v for k, v in p.items() if k != "rows"}
    by = {r["deal_id"]: r for r in p["rows"]}
    assert by[did]["tier"] == "stated", by[did]
    assert by[did_http]["tier"] == "unserved" and by[did_http]["reasons"][:2] == ["sibling_site_terms",
                                                                                  "days_not_in_quote"], by[did_http]
    assert by[did_pb]["tier"] == "unserved" and "sibling_branch_page" in by[did_pb]["reasons"], by[did_pb]
    assert len({did, did_http, did_pb}) == 3
    assert _dump(con) == dump0                                            # the dry run wrote nothing
    log = str(TMP / "brand-site.log")
    got = B.apply(con, p["rows"], log)
    assert (got["tiers_written"], got["identities_written"], got["changed_since_plan"]) == (3, 1, 0), got
    t = T.load(con, [did, did_pb])
    assert t[did]["tier"] == "stated" and t[did_pb]["tier"] == "unserved", t
    r = con.execute("SELECT identity, why, site_elsewhere FROM venue_site_identity WHERE venue_id=?",
                    (OB["venue_id"],)).fetchone()
    assert tuple(r) == ("multi_location", "sibling_site", 0), tuple(r)
    assert B.plan(con)["class_rows"] == 0                                 # idempotent: nothing left of the class
    # ATLAS_BRAND_SITE=0: the released row is unserved again at once, and the job refuses to plan
    os.environ["ATLAS_BRAND_SITE"] = "0"
    try:
        t = T.load(con, [did])[did]
        assert t["tier"] == "unserved" and "brand_site_off" in t["reasons"], t
        # ... every released row (the plan's own check)
        assert all(T.load(con, [r["deal_id"]])[r["deal_id"]]["tier"] == "unserved" for r in p["rows"])
    finally:
        os.environ.pop("ATLAS_BRAND_SITE", None)
    # a later read of each page (ingest / refresh) judges as the job did: a row it kept out stays out
    assert T.tier_deal(con, did, BRAND, url=URL) == "stated"
    assert T.tier_deal(con, did_http, BRAND, url="http://www.wingshack.example/specials") == "unserved"
    assert T.tier_deal(con, did_pb, BRAND + FOOT, url=pb_page) == "unserved"
    con.rollback()
    got = B.undo(con, log)
    assert got == {"restored": 4, "changed_since": 0}, got
    assert _dump(con) == dump0
    # a row re-judged between the plan and the lock is left alone; an owner decision is never planned
    p = B.plan(con)
    T.write(con, did, "confirmed", [], {}, URL, "2026-12-06T00:00:00+00:00")
    con.commit()
    assert B.apply(con, p["rows"], str(TMP / "bs2.log"))["changed_since_plan"] == 1
    assert T.load(con, [did])[did]["tier"] == "confirmed"
    # the site's identity judged again between the plan and the lock: its rows are left alone too
    got = B.undo(con, str(TMP / "bs2.log"))
    T.write(con, did, "unserved", ["site_contradicts"], {"identity": "contradicts", "identity_why": "other_venue"},
            URL, "2026-12-05T18:00:00+00:00")
    con.commit()
    p = B.plan(con)
    assert p["released"] == 1, p["by_outcome"]
    con.execute("UPDATE venue_site_identity SET at='2026-12-06T12:00:00+00:00' WHERE venue_id=?", (OB["venue_id"],))
    con.commit()
    got = B.apply(con, p["rows"], str(TMP / "bs3.log"))
    assert got["tiers_written"] == 0 and got["changed_since_plan"] == len(p["rows"]), got
    con.execute("INSERT INTO deal_override (deal_id, status, reason, at) VALUES (?,?,?,?)",
                (did, "unserved", "test", "2026-12-06T00:00:00+00:00"))
    con.commit()
    p = B.plan(con)
    assert p["owner_skipped"] == 1 and did not in {r["deal_id"] for r in p["rows"]} and p["released"] == 0, p["by_outcome"]


def test_another_businesss_site_stays_out():
    con = store.connect()
    _reset(con)
    _venue(con, OB)
    _venue(con, TAQ)
    did = _deal(con, OB)
    lineage.put_snapshot(con, BRAND + FOOT, URL, "2026-12-05T18:00:00+00:00")
    con.commit()
    p = B.plan(con)
    assert p["class_rows"] == 1 and p["no_identity"] == 1 and not p["rows"], p     # no stored identity: not judged
    _stored_identity(con, TAQ)
    p = B.plan(con)
    assert p["class_rows"] == 1 and p["other_business"] == 1 and p["released"] == 0 and not p["rows"], p
    con.execute("DELETE FROM venue_site_identity")
    con.commit()
    # the same page at the next ingest: still another business's site
    assert T.tier_deal(con, did, BRAND + FOOT, url=URL) == "unserved"
    # an identity stored before the rule (it does not say whose branch the other venue is), the other venue's contact
    # on a page not read now: the two records decide, and another business's site stays out
    for other, want in ((TAQ, "unserved"), (PB, "stated")):
        _venue(con, other)
        _stored_identity(con, other)
        assert T.tier_deal(con, did, BRAND, url=URL) == want, other["name"]
        if want == "stated":
            os.environ["ATLAS_BRAND_SITE"] = "0"
            try:
                assert T.tier_deal(con, did, BRAND, url=URL) == "unserved"
            finally:
                os.environ.pop("ATLAS_BRAND_SITE", None)
        con.rollback()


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
