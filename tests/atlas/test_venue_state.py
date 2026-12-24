#!/usr/bin/env python3
"""Venue states (atlas/venue_state.py), state-aware answers and the demand log. Offline: a temp store, the map layer
stubbed (no network), no model (tests/atlas/_nomodel.py).

  .venv/bin/python tests/atlas/test_venue_state.py        (plain asserts; pytest is not required)
"""
import _nomodel  # noqa: F401  first: no test reaches a model
import json
import os
import re
import sys
import tempfile
import types
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[2]
TMP = Path(tempfile.mkdtemp(prefix="atlas-venue-state-test-"))
os.environ["DEALFINDER_ATLAS_DB"] = str(TMP / "atlas.db")
os.environ["ATLAS_REST_FILE"] = str(TMP / "rests.json")
os.environ["ATLAS_OSM_EXTRACT"] = "0"
for k in ("DEALFINDER_PUBLIC", "ATLAS_VENUE_STATES", "ATLAS_DEMAND_LOG"):
    os.environ.pop(k, None)
sys.path.insert(0, str(ROOT))

venues_stub = types.ModuleType("dealfinder.atlas.venues")
venues_stub.tz_of = lambda lat, lon: "America/Denver"
venues_stub.area_label = lambda lat, lon: "Testville, CO"
venues_stub._label_key = lambda lat, lon: (lat, lon)
venues_stub._meta_get = lambda k: "Testville, CO"
venues_stub.geocode_place = lambda text: None
sys.modules["dealfinder.atlas.venues"] = venues_stub

from dealfinder.atlas import chain_offers as C, ontology as ONT, rank as R, search as S, store, verify as V  # noqa: E402
from dealfinder.atlas import venue_state as VS  # noqa: E402

ONT.holiday_on = lambda day: None                 # an ordinary day, whatever day the suite runs
_seed = {**C.seed_chains(), V.alias_key("mcd"): {"brand_key": "mcd", "name": "McDonald's"}}
C.seed_chains = lambda: _seed

P = (39.7000, -104.9000)          # a read area: one served deal and a venue of every other state
Q = (39.9000, -104.9000)          # 22 km north: never read, no local deal (the nearest is at P)
EMPTY_READ = (39.5000, -104.6000) # every site here was read: nothing unread, so no demand row
con = store.connect()
_n = [0]
TODAY = datetime.now(timezone.utc)
DAY = lambda d: (TODAY - timedelta(days=d)).isoformat(timespec="seconds")  # noqa: E731


def venue(base, north_m, east_m, name, brand=None, website=None, amenity="bar"):
    _n[0] += 1
    lat, lon = base[0] + north_m / 111_000, base[1] + east_m / (111_000 * 0.77)
    vid = f"node/{_n[0]}"
    con.execute("INSERT INTO venues (venue_id,name,norm_name,brand_key,amenity,lat,lon,cell,website,source,fetched_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,'osm',?)", (vid, name, store.norm(name), brand, amenity, lat, lon,
                                                       store.cell_of(lat, lon), website, store.now_iso()))
    return vid


def deal(vid, title, scope="venue", brand=None, start="16:00", end="19:00"):
    d = {"scope": scope, "venue_id": vid if scope == "venue" else None, "brand_key": brand if scope == "brand" else None,
         "title": title, "deal_type": "happy_hour", "start_time": start, "end_time": end, "trust": "confirmed"}
    d["value"] = R.value_of({**d, "gates": []})
    host = "venue.example" if scope == "venue" else "www.mcd.example"
    ev = [{"url": f"https://{host}/specials/{_n[0]}", "host": host, "kind": "venue_site" if scope == "venue" else "brand_site",
           "quote": title, "page_confirmed": True, "source_date": "2026-10-20"}]
    did = store.upsert_deal(con, d, {"daypart": ["happy_hour"], "category": ["drinks"]}, ev)
    if scope == "brand":
        C.migrate(con)
    return did


def watch(url, outcome, owner, error=None, days=3):
    con.execute("INSERT OR REPLACE INTO page_watch (url, scope, owner, outcome, error, checked_at) VALUES (?,?,?,?,?,?)",
                (url, "venue", owner, outcome, error, DAY(days)))


IDS = {}
IDS["served"] = venue(P, 100, 0, "Served Bar", website="https://served.example")
IDS["served_deal"] = deal(IDS["served"], "$5 drafts and $6 wells")
watch("https://served.example/", "unchanged_hash", IDS["served"], days=1)
IDS["branch"] = venue(P, 120, 50, "McDonald's", brand="mcd", amenity="fast_food")
IDS["none"] = venue(P, 150, 0, "Quiet Pub", website="https://quiet.example")
watch("https://quiet.example/", "screened_none", IDS["none"], "no_offers", days=10)
IDS["wording"] = venue(P, 200, 0, "Wording Bar", website="https://wording.example")
watch("https://wording.example/", "screened_none", IDS["wording"], "no_offer_stored", days=5)
IDS["watched"] = venue(P, 250, 0, "Watched Bar", website="https://www.watched.example")
watch("https://watched.example/specials", "unchanged_hash", IDS["watched"], days=2)
IDS["refused"] = venue(P, 300, 0, "Fortress Bar", website="https://fortress.example")
watch("https://fortress.example/", "screened_none", IDS["refused"], "refused", days=7)
IDS["dead"] = venue(P, 320, 0, "Gone Grill", website="https://gone.example")
watch("https://gone.example/", "screened_none", IDS["dead"], "dead", days=8)
IDS["noweb"] = venue(P, 350, 0, "Corner Cafe", amenity="cafe")
IDS["social"] = venue(P, 400, 0, "Insta Bar", website="https://www.instagram.com/instabar")
IDS["unread"] = venue(P, 450, 0, "Unread Tavern", website="https://unread.example")
IDS["held"] = venue(P, 500, 0, "Held Bar", website="https://held.example")
IDS["held_deal"] = deal(IDS["held"], "$4 margaritas")
con.execute("INSERT OR REPLACE INTO deal_tier (deal_id, tier, reasons, url, page_checked, src, rule_v, at) "
            "VALUES (?,?,?,?,?,?,?,?)", (IDS["held_deal"], "unserved", "[]", "https://held.example/", DAY(4), "page", 1, DAY(4)))
# Q: never read; two venues with websites, three with none, one chain branch
for i, (nm, web) in enumerate((("North Bar", "https://north.example"), ("North Grill", "https://northgrill.example"),
                               ("Shack A", None), ("Shack B", None), ("Shack C", None))):
    venue(Q, 100 + 60 * i, 0, nm, website=web)
venue(Q, 500, 0, "McDonald's", brand="mcd", amenity="fast_food")
# EMPTY_READ: two sites, both read and showing nothing
for i in range(2):
    v = venue(EMPTY_READ, 100 + 50 * i, 0, f"Read Bar {i}", website=f"https://readbar{i}.example")
    watch(f"https://readbar{i}.example/", "screened_none", v, "no_offers", days=3)
con.commit()


def at5(point):
    tz = ZoneInfo("America/Denver")
    return datetime.now(tz).replace(hour=17, minute=0, second=0, microsecond=0).strftime("%Y-%m-%dT%H:%M:%S")


def ask(point, q=None, **kw):
    VS._IDX["until"] = VS._NEAR["until"] = 0.0          # the indexes see this test's writes at once
    S._READS["until"] = 0.0
    r = S.search(*point, when=at5(point), _now=at5(point), intent=q, **kw)
    S.flush_writes()
    return r


# ---------------------------------------------------------------------------------------------------------------- tests

def test_every_venue_gets_its_state_from_stored_facts():
    r = ask(P)
    st = {v["venue_id"]: v for v in ask(P, radius_m=800, fields="full")["nearby_venues"]}
    want = {"served": "deal_served", "branch": "chain_branch", "none": "checked_none", "wording": "offer_wording_unconfirmed",
            "watched": "offer_wording_unconfirmed", "refused": "unreadable", "dead": "unreadable",
            "noweb": "no_website_on_file", "social": "no_website_on_file", "unread": "not_yet_checked",
            "held": "offer_wording_unconfirmed"}
    for k, s in want.items():
        assert st[IDS[k]]["state"] == s, (k, st[IDS[k]])
    assert st[IDS["none"]]["checked"] == DAY(10)[:10] and st[IDS["refused"]]["why"] == "refused"
    assert st[IDS["dead"]]["why"] == "dead" and st[IDS["social"]]["website"] == "social_or_directory"
    assert st[IDS["held"]]["why"] == "held" and st[IDS["branch"]]["brand_offer"] is False
    assert "checked" not in st[IDS["unread"]] and "checked" not in st[IDS["noweb"]]
    assert st[IDS["served"]]["checked"], st[IDS["served"]]
    # coverage.venue_states counts them (a state not listed: none here)
    assert r["coverage"]["venue_states"]["unreadable"] == 2 and r["coverage"]["venue_states"]["deal_served"] == 1, r["coverage"]
    assert set(r["coverage"]["venue_states"]) <= set(VS.STATES)


def test_a_brand_offer_marks_the_branch_brand_level():
    did = deal(None, "$1 any size soft drink", scope="brand", brand="mcd", start=None, end=None)
    try:
        st = {v["venue_id"]: v for v in ask(P, radius_m=800, fields="full")["nearby_venues"]}
        assert st[IDS["branch"]] == {**st[IDS["branch"]], "state": "chain_branch", "brand_offer": True}, st[IDS["branch"]]
    finally:
        con.execute("DELETE FROM chain_offer WHERE brand_key='mcd'")
        con.execute("DELETE FROM deals WHERE deal_id=?", (did,))
        con.commit()


def test_an_unread_area_says_what_is_around_and_the_nearest_checked_deal():
    r = ask(Q)
    say = r["say"]
    assert r["coverage"]["status"] == "partial" and r["deals"] == [], r["coverage"]
    assert say.startswith(S.UNREAD_NOTE) and "This is not a" not in say, "what was read is said first, once"
    # (review of #99) every place accounted for, in the circle's km as the rest of `say` writes it
    # (here the nearest deal takes the room: the count is said when it fits; the agent has coverage.venue_states)
    whole = VS.around(r["coverage"]["venue_states"], "1.6 km")
    assert whole == "of 6 places to eat or drink within 1.6 km, 1 is a chain branch and none of the other 5 has been " \
        "checked for deals yet", whole
    assert "Of 6 places" in say or len(say) + len(whole) > S.SAY_MAX - 2, say
    assert len(say) <= S.SAY_MAX, len(say)
    assert r["coverage"]["venue_states"] == {"chain_branch": 1, "no_website_on_file": 3, "not_yet_checked": 2}
    near = r["nearest_local"]
    assert near and near[0]["venue"]["name"] == "Served Bar" and near[0]["alt"] == "nearest_local", near
    assert 21_000 < near[0]["venue"]["distance_m"] < 23_000, near
    # (review of #99) always miles, said plainly, and "a drive" beyond walking range; the distance first and once
    assert near[0]["label"] == "nearest checked local deal: about 14 mi away (a drive)", near[0]["label"]
    assert "Nearest checked local deal, about 14 mi away (a drive): " in say and "Served Bar" in say, say
    assert say.count("mi away") == 1 and len(say) <= S.SAY_MAX, say
    assert [v["state"] for v in r["nearby_venues"]][:2] == ["not_yet_checked", "not_yet_checked"], r["nearby_venues"]
    # never a "no deals" claim about a venue nobody read
    assert not re.search(r"\bno (?:local )?deals? (?:found|known|here)\b", say, re.I), say
    # a caller who asked for a radius, or the next page: no nearest row added to `deals`
    assert all(d["venue"]["name"] != "Served Bar" for d in r["deals"])


def test_a_page_watched_only_for_its_menu_prices_is_no_offer_wording():
    from dealfinder.atlas import menu_items as MI
    vid = IDS["served"]
    def state(url, deal=False, other=None, **cols):
        con.execute("INSERT INTO price_seen (place_id, kind, name, price, url, printed, page_hash, source, extractor, diet, first_seen, "
                    "last_seen, created_at) VALUES (?, 'menu_item', 'pho', 16, ?, 'pho', 'h', 'venue_site', 'code', '[]', ?, ?, ?)",
                    (vid, url, DAY(2), DAY(2), DAY(2)))
        watch(url, "unchanged_hash", vid, days=2)
        for c, x in cols.items():
            con.execute(f"UPDATE page_watch SET {c}=? WHERE url=?", (x, url))
        if cols.get("outcome") == "screened_none":
            con.execute("INSERT INTO page_read (url, hash, owner, first_read, read_at) VALUES (?, 'h', ?, ?, ?)", (url, vid, DAY(2), DAY(2)))
            assert MI.watch_pages(con) == 1
        if other:
            watch(url + "/home", "screened_none", vid, other, days=9)
        if deal:
            con.execute("INSERT INTO evidence (deal_id, url) VALUES (?,?)", (IDS["served_deal"], url))
        con.commit()
        VS._IDX["until"] = 0.0
        try:
            return VS.states([{"venue_id": "x", "website": url}], [], con)["x"]["state"]
        finally:
            for t in ("price_seen", "page_watch", "evidence", "page_read"):
                con.execute(f"DELETE FROM {t} WHERE url LIKE ?", (url + "%",))
            con.commit()
            VS._IDX["until"] = 0.0
    assert state("https://m1.example/menu") == "checked_none"
    assert state("https://m2.example/menu", other="no_offers") == "checked_none"
    assert state("https://m0.example/menu", outcome="screened_none", error="no_offers") == "checked_none"
    # offer text found on the page (counted, waiting for the model, read without a deal kept, an old verdict), wording on
    # another page of the site, or a deal read off it: as before
    for i, kw in enumerate(({"offers_stated": 0}, {"offers_stated": 2}, {"needs_extract": 1}, {"extracted_at": DAY(1)},
                            {"outcome": "screened_none", "error": "no_offer_stored"}, {"other": "no_offer_stored"}, {"deal": True})):
        assert state(f"https://m{i + 3}.example/menu", **kw) == "offer_wording_unconfirmed", kw


def test_a_read_area_answer_is_unchanged_but_for_the_new_fields():
    os.environ["ATLAS_VENUE_STATES"] = "0"
    try:
        r0 = ask(P)
    finally:
        os.environ.pop("ATLAS_VENUE_STATES")
    r1 = ask(P)
    assert r0["say"] == r1["say"] and [d["id"] for d in r0["deals"]] == [d["id"] for d in r1["deals"]], (r0["say"], r1["say"])
    assert "nearest_local" not in r1 and "nearby_venues" not in r1, "a local deal here: no list in the lean answer"
    c1 = dict(r1["coverage"])
    assert c1.pop("venue_states") and c1 == r0["coverage"], (c1, r0["coverage"])


def test_switch_off_restores_the_old_answer_exactly():
    os.environ["ATLAS_VENUE_STATES"] = "0"
    try:
        r = ask(Q)
    finally:
        os.environ.pop("ATLAS_VENUE_STATES")
    assert "venue_states" not in r["coverage"] and "nearest_local" not in r and "nearby_venues" not in r, r
    assert r["say"] == S.UNREAD_NOTE, r["say"]


def test_demand_log_is_coarse_wordless_and_only_where_sites_are_unread():
    con.execute("DELETE FROM demand_cell")
    con.commit()
    ask(Q, "tacos under $10 for my secret date with Sam")
    ask(Q, "tacos")
    ask(Q, "happy hour")
    rows = [dict(r) for r in con.execute("SELECT * FROM demand_cell ORDER BY kind")]
    assert [(r["kind"], r["asks"]) for r in rows] == [("happy_hour", 1), ("item", 2)], rows
    cell = f"{int(Q[0] // 0.1)}_{int(Q[1] // 0.1)}"
    assert all(r["cell"] == cell == VS.demand_cell(*Q) and r["unread"] == 2 for r in rows), rows
    blob = json.dumps(rows)
    assert "taco" not in blob and "secret" not in blob and "Sam" not in blob and "39.9" not in blob, blob
    assert set(rows[0]) == {"cell", "day", "kind", "asks", "unread"}, "no client, IP, words or time-of-day column"
    # a next page is not a new ask; an area with every site read logs nothing
    ask(Q, "tacos", exclude=["deadbeef"])
    ask(EMPTY_READ, "tacos")
    assert con.execute("SELECT SUM(asks) FROM demand_cell").fetchone()[0] == 3
    assert VS.most_asked(con)[0]["cell"] == cell
    # retention: a row older than DEMAND_KEEP_DAYS goes on the first ask of a day
    old = (date.today() - timedelta(days=VS.DEMAND_KEEP_DAYS + 1)).isoformat()
    con.execute("INSERT INTO demand_cell VALUES ('1_1', ?, 'any', 5, 1)", (old,))
    con.commit()
    VS._PRUNED["day"] = None
    ask(Q)
    assert con.execute("SELECT COUNT(*) FROM demand_cell WHERE cell='1_1'").fetchone()[0] == 0
    # the switch
    os.environ["ATLAS_DEMAND_LOG"] = "0"
    try:
        n = con.execute("SELECT SUM(asks) FROM demand_cell").fetchone()[0]
        ask(Q, "tacos")
        assert con.execute("SELECT SUM(asks) FROM demand_cell").fetchone()[0] == n
    finally:
        os.environ.pop("ATLAS_DEMAND_LOG")


def test_housekeep_drops_old_demand_rows():
    from dealfinder.atlas import jobs
    old = (date.today() - timedelta(days=VS.DEMAND_KEEP_DAYS + 3)).isoformat()
    con.execute("INSERT OR REPLACE INTO demand_cell VALUES ('2_2', ?, 'any', 1, 1)", (old,))
    con.commit()
    dry = jobs.housekeep(con)
    assert dry["demand_cell"] >= 1 and con.execute("SELECT COUNT(*) FROM demand_cell WHERE cell='2_2'").fetchone()[0] == 1
    jobs.housekeep(con, dry_run=False)
    assert con.execute("SELECT COUNT(*) FROM demand_cell WHERE cell='2_2'").fetchone()[0] == 0


def test_request_log_prune_keeps_30_days_and_is_a_morning_step():
    """(2026-12-15) the privacy page's retention: requests / seen older than 30 days deleted every morning, nothing else."""
    from dealfinder.atlas import jobs
    old = (datetime.now(timezone.utc) - timedelta(days=31)).isoformat(timespec="seconds")
    new = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat(timespec="seconds")
    con.execute("DELETE FROM requests")
    con.execute("DELETE FROM seen WHERE client IN ('pr-old', 'pr-new')")
    con.executemany("INSERT INTO requests (at, lat2, lon2, cell, intent, n_deals, coverage, wall_ms) "
                    "VALUES (?, 1, 1, '0_0', '', 0, 'fresh', 1)", [(old,), (new,)])
    con.executemany("INSERT INTO seen (client, deal_id, first_shown, last_shown, n) VALUES (?, 'd', ?, ?, 1)",
                    [("pr-old", old, old), ("pr-new", new, new)])
    con.commit()
    dry = jobs.prune_request_log(con, dry_run=True)
    assert dry["requests"] == 1 and dry["seen"] == 1 and con.execute("SELECT COUNT(*) FROM requests").fetchone()[0] == 2
    out = jobs.prune_request_log(con)
    assert out["requests"] == 1 and out["seen"] == 1
    assert [r[0] for r in con.execute("SELECT at FROM requests")] == [new]
    assert [r[0] for r in con.execute("SELECT client FROM seen WHERE client LIKE 'pr-%'")] == ["pr-new"]
    sh = (Path(__file__).resolve().parents[2] / "ops" / "atlas-morning.sh").read_text()
    assert "step request-log-prune request-log-prune" in sh
    assert "request-log-prune" in jobs.STORE_ONLY


def test_around_sentence_accounts_for_every_place():
    """(review of #99) chain branches, places whose site was read, and the rest: never a part that leaves the others
    unexplained ("Of 100 places, 26 have websites we have not read" read as if 74 were checked)."""
    z = {k: 0 for k in VS.STATES}
    c = {**z, "chain_branch": 30, "no_website_on_file": 20, "checked_none": 10, "unreadable": 9, "not_yet_checked": 2}
    assert VS.around(c, "2.5 km") == ("of 71 places to eat or drink within 2.5 km, 30 are chain branches and only 10 "
                                      "of the other 41 were checked for deals"), VS.around(c, "2.5 km")
    assert VS.around(c, "2.5 km", True).startswith("of 71 places within 2.5 km, ")
    assert VS.around({**z, "chain_branch": 13, "no_website_on_file": 61, "not_yet_checked": 26}, "1.6 km") == \
        "of 100 places to eat or drink within 1.6 km, 13 are chain branches and none of the other 87 has been checked for deals yet"
    assert VS.around({**z, "chain_branch": 14}, "2.5 km") == "all 14 places to eat or drink within 2.5 km are chain branches"
    assert VS.around({**z, "no_website_on_file": 1}, "1.6 km") == \
        "the one place to eat or drink within 1.6 km has not been checked for deals yet"
    assert VS.around({**z, "not_yet_checked": 4, "offer_wording_unconfirmed": 1}, "1.6 km") == \
        "only 1 of the 5 places to eat or drink within 1.6 km was checked for deals"
    assert VS.around({**z, "chain_branch": 3, "not_yet_checked": 1}, "1.6 km").endswith(
        "3 are chain branches and the other one has not been checked for deals yet")
    assert VS.around(c, "2.5 km", True, True) == "71 places within 2.5 km: 30 chain branches, 10 checked for deals and 31 not checked yet"
    assert VS.around({**z, "chain_branch": 13, "not_yet_checked": 87}, "1.6 km", True, True) == \
        "100 places within 1.6 km: 13 chain branches and 87 not checked yet"
    assert VS.around({**z, "chain_branch": 13, "checked_none": 1, "not_yet_checked": 17}, "2.5 km", True) == \
        "of 31 places within 2.5 km, 13 are chain branches and only 1 of the other 18 was checked for deals"
    assert VS.around({**z, "chain_branch": 2}, "2.5 km") == "both places to eat or drink within 2.5 km are chain branches"
    assert VS.around({**z, "no_website_on_file": 11}, "1.6 km", True, True) == \
        "none of the 11 places within 1.6 km has been checked for deals yet", "one group: the plain sentence"
    assert VS.around(z, "1 km") is None
    # the per-state words never say a venue has no website: none was found yet
    assert VS._PART["no_website_on_file"] == ("has no website found yet", "have no website found yet")


def test_own_pacing_is_not_an_unreadable_site():
    """(review of #99) a watch row `failed` because our own pacing put the fetch off is no read: not_yet_checked."""
    v = venue(P, -300, 0, "Paced Bar", website="https://paced.example")
    watch("https://paced.example/", "failed", v, "paced: next turn after the deadline (Crawl-delay 10 s)", days=1)
    w = venue(P, -320, 0, "Down Bar", website="https://down.example")
    watch("https://down.example/", "failed", w, "HTTP 404", days=1)
    con.commit()
    try:
        st = {x["venue_id"]: x for x in ask(P, radius_m=800, fields="full")["nearby_venues"]}
        assert st[v]["state"] == "not_yet_checked", st[v]
        assert st[w]["state"] == "unreadable" and st[w]["why"] == "failed", st[w]
        assert VS.WHY_TEXT["failed"] == "its page could not be fetched"
    finally:
        con.execute("DELETE FROM page_watch WHERE url IN ('https://paced.example/', 'https://down.example/')")
        con.execute("DELETE FROM venues WHERE venue_id IN (?, ?)", (v, w))
        con.commit()


def test_a_named_venue_whose_site_refused_us_is_not_no_deals_known():
    """(2026-12-16, Crust & Brew) The finder renamed the venue and enrolled its new site (page_watch screened_none /
    no_offers at NEVER_SCREENED: no read made); the site then refused us (a rest on the refusal ladder, in the store's
    meta). The answer said "No deals known for Crust & Brew" as if the site had been read and showed none."""
    from dealfinder.atlas import site_finder as F
    assert VS.NEVER_SCREENED == F.NEVER_SCREENED
    v = venue(P, -400, 0, "Crust & Brew", website="https://crustandbrew.example")
    F.enroll(con, [(v, "https://crustandbrew.example")])
    w = venue(P, -420, 0, "Enrolled Bar", website="https://enrolled.example")
    F.enroll(con, [(w, "https://enrolled.example")])
    now = datetime.now(timezone.utc).timestamp()
    rest = lambda at, until, kind="refusal": json.dumps({"level": 1, "at": at, "until": until, "status": 403,  # noqa: E731
                                                          "why": "HTTP 403", "n": 1, "kind": kind, "cleared": None})
    con.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", ("ladder:crustandbrew.example", rest(now - 86400, now + 86400)))
    # a rest that ended, a cleared key, a shared platform's path and a page key: none of them says the site refused
    x = venue(P, -440, 0, "Old Rest Bar", website="https://oldrest.example")
    con.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", ("ladder:oldrest.example", rest(now - 9 * 86400, now - 86400)))
    con.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", ("ladder:enrolled.example/menu", rest(now, now + 86400, "robots")))
    con.commit()
    try:
        st = {x_["venue_id"]: x_ for x_ in ask(P, radius_m=800, fields="full")["nearby_venues"]}
        day = datetime.fromtimestamp(now - 86400, timezone.utc).date().isoformat()
        assert st[v] == {**st[v], "state": "unreadable", "why": "refused", "checked": day}, st[v]
        assert st[w]["state"] == "not_yet_checked", ("an enrolment row is no read", st[w])
        assert st[x]["state"] == "not_yet_checked", ("a rest that ended says nothing", st[x])
        for q in ("Crust and Brew", "Crust & Brew"):
            r = ask(P, q, radius_m=800)
            assert r["match"]["venue"] == "Crust & Brew" and r["match"]["deals"] == 0, r.get("match")
            assert r["match"]["site"] == {"state": "unreadable", "why": "refused", "checked": day}, r["match"]
            assert r["say"].startswith("We couldn't read Crust & Brew's website (the site refused our reader on "), r["say"]
            assert "so we don't know its deals" in r["say"] and "No deals known" not in r["say"], r["say"]
            assert len(r["say"]) <= S.SAY_MAX
        r = ask(P, "Enrolled Bar", radius_m=800)
        assert r["say"].startswith("We haven't read Enrolled Bar's website yet, so we don't know its deals"), r["say"]
        assert r["match"]["site"] == {"state": "not_yet_checked"}, r["match"]
        # a site read and showing nothing, and a venue with no website: still "No deals known" (both are true)
        r = ask(P, "Quiet Pub", radius_m=800)
        assert r["say"].startswith("No deals known for Quiet Pub") and "site" not in r["match"], (r["say"], r["match"])
        r = ask(P, "Corner Cafe", radius_m=800)
        assert r["say"].startswith("No deals known for Corner Cafe") and "site" not in r["match"], (r["say"], r["match"])
        # the lead alone stands when the nearby offers would run over SAY_MAX; a short answer keeps them
        lead = S.focus_unread_say("No deals known for X. Nearby instead: " + "y" * 400 + ".", "X",
                                  {"state": "unreadable", "why": "robots", "checked": "2026-12-15"})
        assert lead == ("We couldn't read X's website (the site's robots.txt asks readers to stay out; tried Dec 15), "
                        "so we don't know its deals."), lead
        assert S.focus_unread_say("No deals known for X, and no other deals found near Here.", "X",
                                  {"state": "not_yet_checked"}) == \
            "We haven't read X's website yet, so we don't know its deals. No other deals found near Here."
        assert S.focus_unread_say("Local spots here have not been checked.", "X", {"state": "not_yet_checked"}) == \
            "Local spots here have not been checked.", "another lead is left as it is"
    finally:
        con.execute("DELETE FROM meta WHERE k IN ('ladder:crustandbrew.example', 'ladder:oldrest.example', "
                    "'ladder:enrolled.example/menu')")
        con.execute("DELETE FROM page_watch WHERE url IN ('https://crustandbrew.example', 'https://enrolled.example')")
        con.execute("DELETE FROM rescreen_site WHERE url IN ('https://crustandbrew.example', 'https://enrolled.example')")
        con.execute("DELETE FROM venues WHERE venue_id IN (?, ?, ?)", (v, w, x))
        con.commit()


def test_nearest_local_is_capped_at_a_drive():
    """(review of #99) no nearest_local row beyond NEAREST_MAX_M (40 km, about 25 mi; 80 km before)."""
    assert VS.NEAREST_MAX_M == 40_000
    far = (P[0] + 0.5, P[1])                     # about 55 km north of the served deal at P
    assert VS.nearest_candidates(*far, 1600, set()) == [], "nothing farther than 40 km"
    assert VS.nearest_candidates(*Q, 1600, set()), "22 km: offered"
    assert S._miles(22_000) == "about 14 mi away (a drive)" and S._miles(3_000) == "about 1.9 mi away"


def test_demand_rows_are_bounded_per_day():
    """(review of #99) at most DEMAND_NEW_KEYS_DAY new (cell, kind) rows a UTC day per process; a started row still
    counts every ask."""
    keep = VS.DEMAND_NEW_KEYS_DAY
    VS.DEMAND_NEW_KEYS_DAY = 2
    VS._KEYS["day"] = None
    try:
        day = "2026-12-01"
        assert VS.demand_rows(10.0, 10.0, None, 3, day) and VS.demand_rows(20.0, 20.0, None, 3, day)
        assert VS.demand_rows(30.0, 30.0, None, 3, day) == [], "a third new row that day: not written"
        assert VS.demand_rows(10.0, 10.0, None, 1, day), "a row already started still counts"
        assert VS.demand_rows(30.0, 30.0, None, 3, "2026-12-02"), "a new day starts afresh"
        assert len(VS.demand_rows(10.0, 10.0, None, 3, "2026-12-02")[0]) == 4, "(cell, day, kind, unread): no time"
    finally:
        VS.DEMAND_NEW_KEYS_DAY = keep
        VS._KEYS["day"] = None


def test_no_network_and_no_model():
    from dealfinder import llm
    assert llm.model_blocked() if hasattr(llm, "model_blocked") else True
    assert "dealfinder.atlas.venues" in sys.modules and sys.modules["dealfinder.atlas.venues"] is venues_stub


if __name__ == "__main__":
    fns = [f for n, f in sorted(globals().items(), key=lambda kv: 0) if n.startswith("test_") and callable(f)]
    failed = 0
    for f in fns:
        try:
            f()
            print("PASS", f.__name__)
        except Exception as e:  # noqa: BLE001
            failed += 1
            import traceback
            traceback.print_exc()
            print("FAIL", f.__name__, repr(e)[:300])
    print(f"{len(fns) - failed}/{len(fns)} passed")
    sys.exit(1 if failed else 0)
