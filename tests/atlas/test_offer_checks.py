#!/usr/bin/env python3
"""(2026-11-25) Onboarding's wrong rows: tier rule v10 (atlas/offer_checks.py: window_conflict, not_here, venue_closed,
other_city), each reversible with its switch; the no-fetch re-tier from stored page text (`jobs tiers --snapshots`);
meal-menu lines withheld from generic deal asks (rank.meal_menu); audience offers stay labelled. Offline: a
temp DB, no fetch, no LLM. Row shapes are the 2026-11-25 blind read's (The Q, Jet's, Juno, El Dorado, Hokka).

    .venv/bin/python tests/atlas/test_offer_checks.py
"""
import _nomodel  # noqa: F401  (review of #81) first: no test reaches a model (tests/atlas/_nomodel.py)
import json
import os
import sys
import tempfile
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TMP = Path(tempfile.mkdtemp(prefix="atlas-offer-checks-"))
os.environ["DEALFINDER_ATLAS_DB"] = str(TMP / "atlas.db")
os.environ["ATLAS_REST_FILE"] = str(TMP / "rests.json")
os.environ["ATLAS_OSM_EXTRACT"] = "0"
for k in ("ATLAS_WINDOW_CONFLICT", "ATLAS_NOT_HERE", "ATLAS_VENUE_CLOSED", "ATLAS_OTHER_CITY", "ATLAS_MEAL_MENU_DEAL_ASKS"):
    os.environ.pop(k, None)
sys.path.insert(0, str(ROOT))

import socket  # noqa: E402

_connect = socket.socket.connect


def _guard(self, addr):
    if isinstance(addr, tuple) and addr and str(addr[0]) not in ("127.0.0.1", "::1", "localhost"):
        raise AssertionError(f"network connection attempted: {addr}")
    return _connect(self, addr)


socket.socket.connect = _guard

from dealfinder.atlas import intent as I, lineage, offer_checks as C, rank, store, tiers as T  # noqa: E402

PAD = " " + "-" * 600


def test_window_conflict_reads_the_rows_own_words():
    # The Q: title 2-6pm, stored from 20:00; and 8pm-close stored 02:00-06:00 (am / pm lost)
    assert C.window_conflict({"title": "Bar happy hour 2-6pm, drink prices not listed on page", "start_time": "20:00"},
                             "bar happy hour 2:00 pm - 6:00 pm & 8:00 pm - close") == "title"
    assert C.window_conflict({"title": "Late-night bar happy hour 8pm-close Mon-Wed", "start_time": "02:00",
                              "end_time": "06:00"}, "bar happy hour 2:00 pm - 6:00 pm & 8:00 pm - close") == "title"
    assert C.window_conflict({"title": "Daily happy hour and late-night bites", "start_time": "03:00", "end_time": "06:00"},
                             "happy hour 3pm - 6pm late night 10pm") == "night"
    # agreeing rows: one of the title's windows, a "from 10pm" start, an end-only title, no stored start, a real 2am
    keep = [({"title": "Happy hour Mon-Thu 3-6pm, Fri-Sat from 10pm", "start_time": "22:00"}, ""),
            ({"title": "Happy hour 4-7pm daily", "start_time": "16:30"}, ""),
            ({"title": "Happy hour until 8pm every night", "start_time": "16:00"}, "happy hour until 8pm"),
            ({"title": "Happy hour 4-7pm", "start_time": None}, ""),
            ({"title": "After hours: $5 slices 2am-4am", "start_time": "02:00", "end_time": "04:00"}, "2am-4am"),
            ({"title": "Breakfast special", "start_time": "06:00", "end_time": "11:00"}, "6-11 pm typo")]
    for r, q in keep:
        assert C.window_conflict(r, q) is None, r


def test_not_here_and_venue_closed_read_the_page():
    jets = "this store is not yet ready for text ordering request text ordering close store coupon copy continue"
    assert C.not_here("", jets) == "this store is not yet ready"
    page = "happy hour drinks menu wed 1/2 price bottles of wine. this menu is not available at this location. " + PAD
    assert C.not_here(page, "wed 1/2 price bottles of wine")
    assert C.not_here("text your order to get 15% off. order now" + PAD, "text your order to get 15% off") is None
    assert C.not_here("", "brickell: happy hour 3-7pm. doral: this location does not offer happy hour") is None
    assert C.venue_closed("juno is closed for the season. see you in spring 2027! tuesday specials $20 pitchers")
    assert C.venue_closed("sun cafe organics is currently closed for renovations. please visit")
    assert C.venue_closed("thanks for a great summer! we're closed for the winter, but we'll be back in spring 2027")
    for t in ("our biergarten is closed for the season. see you in spring", "lunch temporarily closed until further notice",
              "carmel, in - temporarily closed columbus, oh", "we are closed thanksgiving day", "closed mondays",
              "happy hour 5pm-7pm ace café hours closed for the season. see you in may"):
        assert C.venue_closed(t) is None, t


def test_a_closed_season_holds_the_venue_until_the_day_its_page_gives():
    """(2026-12-22) Fat Fish: "closed for season! see you april 2027" on the site's own page, its deals on a menu PDF."""
    from dealfinder.atlas import venues as V
    today = "2026-12-23"
    for t, to in (("closed for season! see you april 2027", "2027-03-31"),
                  ("we are closed for the 2026 season. thank you to our loyal customers", "2027-01-22"),   # no date: 30 days
                  ("we are closed for the season thank you all! see you in may, 2027", "2027-04-30"),
                  ("we're closed for the winter, reopening march 14", "2027-03-13"),
                  ("we are closed until spring 2027", "2027-02-28"),
                  ("the noodle bar is temporarily closed for repairs. we will share updates here", "2027-01-22")):
        got = V.closure_from_page(f"<p>{t}</p>", today)
        assert got and got[:2] == (today, to), (t, got)
    for t in ("closed for the season. see you in april 2026!",                              # that return has passed
              "our dog-friendly patio is the perfect spot to relax with friends. (closed for winter - reopening may 6)",
              "cantina hours sunday-thursday 12pm-9pm roof hours closed for the season!",
              "we will be closed from monday, dec 23rd to sun dec 29th",                      # 2024's: in 2026 it is a wednesday
              "our coffee bar is temporarily closed for repairs - reopening spring 2027", "biergartenlogo ko closed for the "
              "season. see you next spring!", "pizza garden hours (closed for season)", "the noodle bar is temporarily closed for repairs. "
              "we will share reopening updates here. our korean bbq next door remains open", "monday closed for winter",
              "the goat - hampton closed for the season the goat - manchester monday - friday: 4 pm to 1 am"):
        assert V.closure_from_page(f"<p>{t}</p>", today) is None, t
    # (review) a notice left up on or after the day of its return holds nothing: no year is not next year
    t = "<p>closed for the season! reopening march 14</p>"
    assert V.closure_from_page(t, "2027-03-13")[1] == "2027-03-13"
    assert V.closure_from_page(t, "2027-03-14") is None and V.closure_from_page(t, "2027-06-15") is None
    for t in ("we are closed for the winter break", "patio seating is currently closed for the season",
              "our food truck is now closed for the season", "our sister bar the owl is temporarily closed for repairs",
              "the bar next door is temporarily closed for repairs"):
        assert V.closure_from_page(f"<p>{t}</p>", today) is None, t
    assert V.closure_from_page("<p>we are closed november 9 through november 16. closed for season! see you april 2027</p>",
                               "2026-11-10")[1] == "2026-11-16"       # the page's own dates first


def test_a_venue_that_says_it_closed_for_good_goes_on_the_closed_list():
    """(2026-12-23) Pa'ina's own home page gave its last day, July 11, and its deals were still served in December."""
    today = "2026-12-23"
    for t in ("we will be closing due to the sale of our building ... before we're officially closed! our last day of service will be "
              "saturday july 11th", "january 24, 2026 will be our last day open", "kite club will close its doors on avenue c, august 1st",
              "wayward fare closed its doors on october 2", "as of january 1, 2024 the pub is permanently closed for business"):
        assert C.closed_for_good(t, today), t
    for t in ("our last day of service is january 17", "(permanently closing on december 31st)", "we will close our doors at the end of the year",
              "the inn closed its doors in 1987. thirty years later", "a fire closed our doors. we rebuilt and reopened",
              "the deli is permanently closed", "our online pre-sale is officially closed", "college park permanently closed. see all locations",
              "twenty years after wave waikiki closed its doors", "open until we close our doors", "closed mondays",
              # (review of #480) a pause or a part: these venues are open, or come back
              "we're officially closed for the season! counting down to spring 2027", "we officially closed our doors for the season in october",
              "it is bittersweet as we announce that we are officially closed for the season", "riverpark will close its doors beginning december 19th "
              "for our kitchen renovations", "for the safety of staff we are officially closed for sunday and monday", "the last day open to the public "
              "this term is nov. 20th", "downtown oakland bar night heron to close its doors", "closed for good friday", "our lunch buffet is permanently closed",
              "we have permanently closed our dining room and now offer takeout and delivery", "voting is officially closed",
              "our last day of service before winter break was december 20", "our sister restaurant has permanently closed"):
        assert C.closed_for_good(t, today) is None, t
    from dealfinder.atlas import search
    con = store.connect()

    def page(n, url, text, day):
        con.execute("INSERT OR IGNORE INTO venues (venue_id, name, lat, lon, cell, website) VALUES (?, 'Q', 1, 1, 'x', ?)", (f"node/gone{n}", url))
        con.execute("INSERT OR REPLACE INTO page_read (url, hash, owner, read_at, first_read) VALUES (?,?,?,?,?)",
                    (url, lineage.put_snapshot(con, text), f"node/gone{n}", day, day))

    def closed(day):
        C.closed_sites(con, day)
        search._CLOSED_VENUES["at"] = 0
        return {v[-1] for v in search._closed_venues(con) if v.startswith("node/gone")}
    notice = "the last day of operation will be sunday, april 26th. thank you all"
    page(1, "https://p.test/", notice, "2026-12-20")
    page(1, "https://p.test/menu", "tacos $12", "2026-12-22")
    page(3, "https://q.test/3", "spring street [permanently closed]", "2026-12-20")                 # two branches, a page each: neither
    page(4, "https://www.q.test/4", "spring street [permanently closed]", "2026-12-20")
    page(5, "https://r.test/article/roundup", "bar night heron has closed its doors", "2026-12-20")
    con.execute("INSERT INTO meta VALUES ('closed:node/gone2', ?)", (json.dumps({"src": "news", "url": "https://s.test/"}),))
    page(2, "https://s.test/", "tacos $12", "2026-12-20")                                           # made by hand: stays
    assert closed(today) == {"1", "2"}
    assert closed("2027-02-01") == {"1", "2"}                                                       # within 90 days of the next april 26
    page(1, "https://p.test/", "we have permanently closed. thank you all", "2027-02-01")               # reworded: not back for a day
    assert closed("2027-02-01") == {"1", "2"}
    page(1, "https://p.test/", "we have a new owner. tacos $12", "2027-02-02")
    assert closed("2027-02-03") == {"2"}
    # (2026-12-23) closed for the season: the deals wait for the return the page gives
    page(6, "https://t.test/", "closed for the season! see you april 2027", "2026-12-20")
    con.execute("INSERT INTO deals (deal_id, venue_id, scope, title, status, trust) VALUES ('gone6', 'node/gone6', 'venue', '$5 tacos', 'active', 'confirmed')")

    def start():
        return con.execute("SELECT valid_from FROM deals WHERE deal_id='gone6'").fetchone()[0]
    assert "6" not in closed(today) and start() == "2027-04-01"
    page(6, "https://t.test/", "closed for the season! see you march 2027", "2027-01-10")
    closed("2027-01-10")
    assert start() == "2027-03-01"
    page(6, "https://t.test/", "we're napping until march. tacos $5", "2027-02-20")                    # reworded: held to its date
    closed("2027-02-20")
    assert start() == "2027-03-01"
    # a deal that starts by itself the day after a closure still ahead keeps its start
    page(7, "https://u.test/", "we will be closed december 24 - december 25", "2026-12-20")
    con.execute("INSERT INTO deals (deal_id, venue_id, scope, title, status, trust, valid_from) VALUES ('gone7', 'node/gone7', 'venue', 'x', 'active', "
                "'confirmed', '2026-12-26')")
    for day in (today, today, "2026-12-24"):
        closed(day)
        assert con.execute("SELECT valid_from FROM deals WHERE deal_id='gone7'").fetchone()[0] == "2026-12-26", day


VENUE = {"venue_id": "node/7", "name": "El Dorado Sports Bar", "addr": "4134 N 67th Ave, Phoenix", "amenity": "bar",
         "website": "https://eldorado.example/", "lat": 33.49, "lon": -112.20}


def _put(con, d, quote, basis, url="https://eldorado.example/menu", vid="node/7", venue=VENUE):
    con.execute("INSERT OR REPLACE INTO venues (venue_id,name,norm_name,amenity,lat,lon,cell,website,addr,source) VALUES "
                "(?,?,?,?,?,?,?,?,?,'osm')", (vid, venue["name"], store.norm(venue["name"]), venue["amenity"], venue["lat"],
                                              venue["lon"], store.cell_of(venue["lat"], venue["lon"]), venue["website"],
                                              venue["addr"]))
    did = store.upsert_deal(con, {"scope": "venue", "venue_id": vid, "trust": "confirmed", **d}, {"basis": basis},
                            [{"url": url, "kind": "venue_site", "quote": quote, "page_confirmed": 1}])
    con.commit()
    return did


def test_rule_v10_unserves_reversibly_and_the_snapshot_retier_needs_no_fetch():
    con = store.connect()
    q = "bar happy hour 2:00 pm - 6:00 pm & 8:00 pm - close"
    did = _put(con, {"title": "Bar happy hour 2-6pm", "deal_type": "happy_hour", "start_time": "20:00"}, q,
               ["special_price", "time_limited"])
    page = f"the q 660 washington st boston daily promotions {q} all specials menus" + PAD
    assert T.tier_deal(con, did, page) == "unserved"
    reasons, feat = con.execute("SELECT reasons, features FROM deal_tier WHERE deal_id=?", (did,)).fetchone()
    feat = json.loads(feat)
    assert reasons == "window_conflict" and feat["v10"] == ["window_conflict"], (reasons, feat.get("v10"))
    assert T.load(con, [did])[did]["tier"] == "unserved"
    os.environ["ATLAS_WINDOW_CONFLICT"] = "0"
    try:
        t = T.load(con, [did])[did]
        assert t["tier"] == feat["without_v10"][0] != "unserved" and "v10_off" in t["reasons"], t
    finally:
        os.environ.pop("ATLAS_WINDOW_CONFLICT", None)
    # the closed venue, re-tiered from the page text stored with the row (page_snapshot), nothing fetched
    q2 = "tuesday specials $20 margarita pitchers $5 margaritas all day"
    did2 = _put(con, {"title": "$20 margarita pitchers on Tuesdays", "deal_type": "price_point", "days": [1], "price": 20.0},
                q2, ["special_price", "time_limited"], url="https://juno.example/specials", vid="node/8",
                venue={**VENUE, "name": "Juno", "website": "https://juno.example/"})
    text = f"juno 1033 spring garden st juno is closed for the season. see you in spring 2027! {q2}" + PAD
    lineage.put_snapshot(con, text, "https://juno.example/specials", store.now_iso())
    con.execute("INSERT OR REPLACE INTO deal_tier (deal_id, tier, reasons, features, url, page_checked, src, rule_v, at) "
                "VALUES (?, 'confirmed', '', '{}', ?, '2026-11-20T10:00:00+00:00', 'page', 9, '2026-11-20')",
                (did2, "https://juno.example/specials"))
    con.commit()
    got = T.backfill(con, pages={}, fetch=False, dry_run=True)
    assert got["fetched"] == 0 and "from_snapshots" not in got, got
    got = T.backfill(con, pages={}, fetch=False, dry_run=True, snapshots=True)
    assert got["from_snapshots"] >= 1 and got["by_reason"].get("venue_closed") == 1, got
    T.backfill(con, pages={}, fetch=False, snapshots=True)
    assert T.load(con, [did2])[did2]["reasons"] == "venue_closed"
    # on a snapshot only a rule-v10 check changes a row: a clean page does not promote a stored `stated` row
    q3 = "taco tuesday $2 tacos all day"
    did3 = _put(con, {"title": "Taco Tuesday $2 tacos", "deal_type": "price_point", "days": [1], "price": 2.0}, q3,
                ["special_price", "time_limited"], url="https://tacos.example/specials", vid="node/11",
                venue={**VENUE, "name": "Taco Spot", "website": "https://tacos.example/"})
    lineage.put_snapshot(con, f"taco spot 4134 n 67th ave, phoenix {q3}" + PAD, "https://tacos.example/specials",
                         store.now_iso())
    con.execute("INSERT OR REPLACE INTO deal_tier (deal_id, tier, reasons, features, url, page_checked, src, rule_v, at) "
                "VALUES (?, 'stated', 'identity_unknown', '{}', ?, ?, 'page', 9, '2026-11-20')",
                (did3, "https://tacos.example/specials", store.now_iso()))
    con.commit()
    got = T.backfill(con, pages={}, fetch=False, snapshots=True)
    assert T.load(con, [did3])[did3]["tier"] == "stated" and got.get("snapshot_kept", 0) >= 1, got
    # a snapshot older than the row's last read is not used for it: the row keeps its tier
    con.execute("UPDATE deal_tier SET tier='stated', reasons='', page_checked=? WHERE deal_id=?",
                ("2099-01-01T00:00:00+00:00", did2))
    con.commit()
    got = T.backfill(con, pages={}, fetch=False, dry_run=True, snapshots=True)
    assert got.get("snapshot_older", 0) >= 1 and not got["by_reason"].get("venue_closed"), got
    # ... unless the watcher read the page after the snapshot and saw no change since: then the snapshot is the page
    con.execute("INSERT OR REPLACE INTO page_watch (url, scope, owner, checked_at, changed_at) VALUES (?, 'venue', "
                "'node/8', '2099-01-01T00:00:00+00:00', NULL)", ("https://juno.example/specials",))
    con.commit()
    got = T.backfill(con, pages={}, fetch=False, dry_run=True, snapshots=True)
    assert got["by_reason"].get("venue_closed") == 1, got
    con.execute("UPDATE page_watch SET changed_at='2098-01-01T00:00:00+00:00'")
    con.commit()
    got = T.backfill(con, pages={}, fetch=False, dry_run=True, snapshots=True)
    assert not got["by_reason"].get("venue_closed"), got


def test_other_city_site():
    # El Dorado: the site prints one address, in Scottsdale; the venue is in Phoenix (its own place names)
    t = "el dorado bar and grill wednesday cheese steak $12 contact 8708 e. mcdowell road \x03scottsdale, az 480-555-0120"
    ctx = {"cities": {"scottsdale", "phoenix"}, "names": ["phoenix", "maryvale"], "phones": ["6025550101"]}
    sig = T.site_identity(VENUE, [("https://eldorado.example/menu", t)], ctx)
    assert sig["identity"] == "contradicts" and sig["why"] == "other_city", sig
    assert sig["without_oc"][0] == "unknown"
    os.environ["ATLAS_OTHER_CITY"] = "0"
    try:
        assert T.site_identity(VENUE, [("https://eldorado.example/menu", t)], ctx)["identity"] == "unknown"
    finally:
        os.environ.pop("ATLAS_OTHER_CITY", None)
    # the same address in the venue's own city, or the venue's phone on the page: not another place's
    assert T.site_identity(VENUE, [("u", t.replace("scottsdale", "phoenix"))], ctx)["why"] != "other_city"
    assert T.site_identity(VENUE, [("u", t + " (602) 555-0101")], ctx)["identity"] != "contradicts"


def _deal(title, quote, basis, url="https://hokka.example/"):
    return {"deal_id": "m1", "scope": "venue", "title": title, "tags": {"basis": list(basis)},
            "evidence": [{"url": url, "quote": quote}]}


def test_meal_menu_lines_are_withheld_from_deal_asks_only():
    now = datetime(2026, 11, 24, 12, 0)
    deals, cheap, plain = I.parse("deals near me", now), I.parse("cheap lunch near me", now), \
        I.parse("sushi near me", now)
    b = ("bundle_price", "days_unstated", "hours_unstated", "lunch_special", "special_price")
    hokka = _deal("Lunch sushi sets: tuna, mixed or salmon sushi lunch set $16.95 each",
                  "tuna sushi lunch set $16.95 5 pcs tuna sushi w/ tuna roll", b)
    combo = _deal("Breakfast combo $13.99: pancakes or french toast with two eggs", "breakfast combo $13.99 choice of two "
                  "pancakes", b, url="https://diner.example/food-menu")
    assert rank.everyday_withheld(hokka, deals) and rank.everyday_withheld(combo, deals)
    assert not rank.everyday_withheld(hokka, cheap) and not rank.everyday_withheld(hokka, plain)
    # the page or words call it an offer, a prix fixe, a timed lunch special: kept
    assert not rank.everyday_withheld(_deal("Lunch special entrees $9.25", "lunch special 16 entrees $9.25", b), deals)
    assert not rank.everyday_withheld(_deal("2-course lunch $30", "2 course lunch | $30.00 per person", b), deals)
    assert not rank.everyday_withheld(_deal("Lunch sets $16.95", "lunch set $16.95", b, url="https://x.example/specials"),
                                      deals)
    assert not rank.everyday_withheld(_deal("Early bird entrées $10", "early bird veal parmigiana $10.00", b), deals)
    # (review of #69) an ask that names lunch keeps the lunch sets / boxes as leads; a generic deal ask does not
    for ask in ("lunch specials near me", "lunch deals near me"):
        assert not rank.everyday_withheld(hokka, I.parse(ask, now)), ask
    assert rank.everyday_withheld(hokka, I.parse("specials near me", now))
    timed = {**hokka, "start_time": "11:30", "end_time": "14:30"}
    assert not rank.everyday_withheld(timed, deals)
    os.environ["ATLAS_MEAL_MENU_DEAL_ASKS"] = "1"
    try:
        assert not rank.everyday_withheld(hokka, deals)
    finally:
        os.environ.pop("ATLAS_MEAL_MENU_DEAL_ASKS", None)


def test_restricted_offers_stay_served_with_their_label():
    # (decision: label, not removal) the blind read's industry-only and student-only rows are served labelled; no v10
    # check removes an audience offer, and an ordinary senior / kids offer is not unserved by any of them
    chimba = {"title": "Industry Mondays: all-day happy hour from 12pm", "tags": {"gate": ["industry"]}}
    tony = {"title": "Student ID discount on weekly specials, 3:00-5:00 pm", "tags": {"gate": ["student"]}}
    assert rank.condition_of(chimba) == "service-industry workers only"
    assert rank.condition_of(tony) == "students only"
    for r in ({"title": "Seniors 10% off every Tuesday", "start_time": None}, {"title": "Kids eat free on Tuesdays"}):
        assert C.window_conflict(r, "") is None and C.not_here("", r["title"]) is None


def test_review69_closures_meal_reason_and_snapshot_read_time():
    # a closure on a site of several places can be another branch's; one whose year has passed has ended
    assert C.venue_closed("happy hour 3-6. we are closed until 2025") is None
    assert C.venue_closed("we are closed until 2099. see you then")
    f = T.features({"title": "Happy hour", "start_time": None}, {}, "happy hour 4-7pm", "https://multi.example/hh",
                   {"venue_id": "node/1", "name": "X"}, "midtown is temporarily closed for renovations. happy hour 4-7pm"
                   + PAD, None, "2026-11-25", ident={"identity": "multi_location", "why": "several_places_unmatched"})
    assert not f.get("venue_closed"), f.get("venue_closed")
    # debug.withheld names a meal-menu line as such
    from dealfinder.atlas import search as SR
    con = store.connect()
    did = _put(con, {"title": "Tuna sushi lunch set $16.95", "deal_type": "price_point", "price": 16.95},
               "tuna sushi lunch set $16.95", ["bundle_price", "days_unstated", "hours_unstated", "lunch_special"],
               url="https://hokka.example/menu", vid="node/21", venue={**VENUE, "name": "Hokka"})
    wh = SR.withheld_rows(con, [did], [], meal_ids=[did])
    assert wh[did]["reason"] == "meal_menu_deal_ask", wh
    assert SR.withheld_rows(con, [did], [])[did]["reason"] == "everyday_deal_ask"
    # a row the snapshot re-tier takes out keeps its last read time, not the older snapshot's
    q = "tuesday specials $20 margarita pitchers"
    did2 = _put(con, {"title": "$20 margarita pitchers on Tuesdays", "deal_type": "price_point", "days": [1], "price": 20.0},
                q, ["special_price", "time_limited"], url="https://juno2.example/specials", vid="node/22",
                venue={**VENUE, "name": "Juno Two", "website": "https://juno2.example/"})
    lineage.put_snapshot(con, f"juno two is closed for the season. see you in spring 2027! {q}" + PAD,
                         "https://juno2.example/specials", "2026-11-20T08:00:00+00:00")
    con.execute("INSERT OR REPLACE INTO deal_tier (deal_id, tier, reasons, features, url, page_checked, src, rule_v, at) "
                "VALUES (?, 'confirmed', '', '{}', ?, '2026-11-20T12:00:00+00:00', 'page', 9, '2026-11-20')",
                (did2, "https://juno2.example/specials"))
    con.commit()
    T.backfill(con, pages={}, fetch=False, snapshots=True)
    tier, pc = con.execute("SELECT tier, page_checked FROM deal_tier WHERE deal_id=?", (did2,)).fetchone()
    assert tier == "unserved" and pc.startswith("2026-11-20T12:00"), (tier, pc)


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
