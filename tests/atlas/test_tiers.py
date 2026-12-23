#!/usr/bin/env python3
"""Serving tiers of local deals (atlas/tiers.py) and how the answer path serves them (search.tier_lead, _shape, _one,
the summary sentence). Offline: a temp graph; page texts are given, nothing is fetched.

  .venv/bin/python tests/atlas/test_tiers.py        (plain asserts; pytest is not required)
"""
import _nomodel  # noqa: F401  (review of #81) first: no test reaches a model (tests/atlas/_nomodel.py)
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TMP = Path(tempfile.mkdtemp(prefix="atlas-tiers-test-"))
os.environ["DEALFINDER_ATLAS_DB"] = str(TMP / "atlas.db")
os.environ["ATLAS_REST_FILE"] = str(TMP / "rests.json")       # never the machine's shared rests
os.environ["ATLAS_OSM_EXTRACT"] = "0"
sys.path.insert(0, str(ROOT))

from dealfinder.atlas import search as S, store, tiers as T  # noqa: E402

TODAY = "2026-11-20"
VENUE = {"venue_id": "node/1", "name": "The Gin Mill", "addr": "442 Amsterdam Avenue", "amenity": "bar",
         "website": "https://ginmill.example/", "lat": 40.7845, "lon": -73.9775}
HH = {"title": "Happy hour Mon-Fri 4-7pm: $5 drafts", "days": [0, 1, 2, 3, 4], "start_time": "16:00", "end_time": "19:00",
      "deal_type": "happy_hour", "valid_to": None}
Q = "happy hour monday - friday 4pm - 7pm $5 drafts"
# (a real page has more than a few words: under tiers.THIN_PAGE visible characters a page is treated as unread)
PAD = " " + "-" * 600
PAGE = f"the gin mill 442 amsterdam ave, new york, ny 10024 (212) 555-0121 drinks food {Q} trivia tuesdays" + PAD


def judge(row=None, quote=Q, page=PAGE, venue=None, tags=None, branch=None):
    ev = [{"url": "https://ginmill.example/", "quote": quote, "kind": "venue_site", "page_confirmed": 1}]
    return T.judge({**HH, **(row or {})}, tags or {"basis": ["time_limited"]}, ev, {**VENUE, **(venue or {})},
                   page + PAD if page else page, branch, TODAY)


def test_confirmed_when_every_check_holds():
    tier, why, f = judge()
    assert tier == "confirmed" and why == [], (tier, why)
    assert f["on_page"] and f["days_agree"] and f["hours_agree"] and f["one_window"] and f["own_on_page"]


def test_quote_not_on_page_is_unserved():
    tier, why, _ = judge(page="the gin mill 442 amsterdam ave burgers and fries open daily from noon")
    assert tier == "unserved" and "quote_not_on_page" in why


def test_passed_date_is_unserved():
    tier, why, _ = judge(row={"valid_to": "2026-11-01"})
    assert tier == "unserved" and "passed" in why


def test_2026_12_22_a_venues_own_location_page_makes_the_brands_site_its_own():
    own, at = "https://www.hookreel.test/location/glen-burnie/", "7400 Ritchie Hwy, Glen Burnie"
    page = "hook & reel glen burnie 7400 ritchie highway, glen burnie, md 21061"
    for url, ok in (("https://hookreel.test/specials/", True), (own + "menu", True),
                    ("https://hookreel.test/location/livonia/", False), ("https://hookreel.test/location/glen-burnie-2/", False),
                    ("https://other.test/specials/", False)):
        assert T.own_location(own, url, at, page) == ok, url
    assert not T.own_location("https://thelibrary.test/", "https://thelibrary.test/happenings/", at, page)
    text = "tuesday $5 burgers all day. call 410-555-0101 or 734-555-0102 " + "seafood boil and more " * 20
    row = {"title": "$5 burgers", "days": [1], "items": [], "scope": "venue", "checked": True}
    ident = {"identity": "contradicts", "why": "other_area", "pages": 1, "matched": [], "other_area": True}
    for site, located, served in ((own, page, True), ("https://hookreel.test/", page, False), (own, None, False),
                                  (own, "hook & reel glen burnie 6718 ritchie hwy", False)):
        f = T.features(row, {}, "tuesday $5 burgers all day", "https://hookreel.test/specials/",
                       {"name": "Hook & Reel", "website": site, "addr": at, "location_page": located}, text, None, "2031-11-28", ident)
        tier, why = T.decide(f)
        assert (tier == "stated") == served and (tier == "unserved") != served, (site, located, tier, why)


def test_2026_12_22_a_location_page_with_another_street_is_not_the_venues_own():
    """The chain's page for the town, at another street than ours, or one that never names our street: another store."""
    peaks, wings = "https://peaks.test/locations/plano-tx", "https://wings.test/locations/jones-rd/"
    for site, addr, page, ok in (
            (peaks, "1700 N. Central Expwy", "peaks plano 3312 n. central expwy plano, tx 75074", False),
            (peaks, "3312 N Central Expressway", "peaks plano 3312 n. central expwy plano, tx 75074", True),
            (wings, "10903 Jones Rd", "wings jones rd locations: 2240 navigation blvd. | 5324 atascocita rd.", False),
            (wings, "10903 Jones Rd", "", False), (wings, "", "10903 jones rd", False), (wings, "10903", "10903 jones rd", False),
            (wings, "468 SR-436", "468 w state rd 436 altamonte springs, fl 32714", True),
            (wings, "468 SR-436", "468 w state rd 434 altamonte springs, fl 32714", False)):
        assert T.own_location(site, site.split("/loc")[0] + "/specials", addr, page) == ok, (addr, page)


def test_another_branch_page_is_unserved_unless_the_venue_is_on_it():
    other = f"our locations: 12 main st, hoboken, nj 07030 (201) 555-0101 | 9 river rd, edgewater, nj 07020 (201) 555-0199 {Q}"
    tier, why, _ = judge(page=other)
    assert tier == "unserved" and "other_branch_page" in why, why
    ours = other + " | 442 amsterdam ave, new york, ny 10024"
    tier, why, _ = judge(page=ours)
    assert tier == "stated" and "several_places_on_page" in why, (tier, why)


def test_plain_menu_section_is_not_an_offer():
    q = "monday - friday | 12 pm - 3 pm lunch menu hongdae makguksu (cold buckwheat noodles) $17.00"
    tier, why, _ = judge(row={"title": "Mon-Fri 12-3pm lunch menu: makguksu $17", "start_time": "12:00", "end_time": "15:00",
                              "deal_type": "special"}, quote=q, page=f"side menu fried rice $7.00 {q} chilled noodles")
    assert tier == "unserved" and "not_an_offer" in why, (tier, why)
    q2 = "$20 brunch menu - available on saturday & sunday 12pm - 3pm"       # a priced set menu is an offer
    _t, why2, _ = judge(row={"title": "$20 weekend brunch", "days": [5, 6], "start_time": "12:00", "end_time": "15:00"},
                        quote=q2, page=f"welcome {q2} reservations")
    assert "not_an_offer" not in why2


def test_service_hours_line_never_confirmed():
    q = "bagels & schmears available monday, tuesday, wednesday, thursday, friday 6:30 am - 10:00 am bagel $2.25"
    tier, why, _ = judge(row={"title": "$2.25 bagel, weekdays 6:30-10am", "start_time": "06:30", "end_time": "10:00",
                              "deal_type": "price_point"}, quote=q, page=f"slices $5.25 {q} out of stock")
    assert tier == "stated" and "no_offer_words" in why, (tier, why)


def test_kids_menu_line_never_confirmed_unless_the_row_is_a_kids_offer():
    q = "saturday & sunday 10am-3pm french toast & fruit $8.00 pancakes & fruit $8.00 special"
    page = f"desserts $10 kids menu {q} comes with milk or juice"
    tier, why, _ = judge(row={"title": "Weekend breakfast plates $8", "days": [5, 6], "start_time": "10:00",
                              "end_time": "15:00"}, quote=q, page=page)
    assert tier == "stated" and "kids_line" in why, (tier, why)
    _t, why2, _ = judge(row={"title": "Kids eat $8 plates on weekends", "days": [5, 6], "start_time": "10:00",
                             "end_time": "15:00"}, quote=q, page=page, tags={"gate": ["kids"]})
    assert "kids_line" not in why2


def test_ordinal_weekday_is_not_weekly():
    q = "2nd saturday suds beer bust $3 drafts of bud light 8pm to midnight."
    tier, why, _ = judge(row={"title": "$3 drafts second Saturday", "days": [5], "start_time": "20:00", "end_time": "00:00",
                              "deal_type": "special"}, quote=q, page=f"wednesday $5 wells. {q} 3rd saturday leather night")
    assert tier == "stated" and "ordinal_weekday" in why, (tier, why)
    for words in ("first friday", "last sunday", "every other tuesday", "monthly"):
        assert T._ORDINAL.search(words), words


def test_review_widget_text_is_not_the_venues_claim():
    page = f"great place for football. review by - yelp kate b.: i love this place. {Q}! staff is friendly. review by - yelp"
    tier, why, _ = judge(page=page)
    assert tier == "stated" and "review_text" in why, (tier, why)


def test_multi_branch_business_never_confirmed():
    tier, why, _ = judge(branch="brand_key")
    assert tier == "stated" and why == ["multi_branch"], why
    assert T.multi_branch(None, {"name": "Zephyrine Slice Co", "brand_key": "zephyrine slice"}) == "brand_key"
    assert T.multi_branch(None, {"name": "Keavan's Port",
                                 "website": "https://www.jdwetherspoon.com/pubs/all-pubs/ireland/keavans-port"}) == "branch_page"
    assert T.multi_branch(None, {"name": "The Gin Mill"}) is None


def test_schedule_must_be_in_the_quote_and_agree():
    tier, why, _ = judge(quote="$5 drafts", page=f"happy hour monday - friday 4pm - 7pm | $5 drafts")
    assert tier == "stated" and "days_not_in_quote" in why and "hours_not_in_quote" in why, why
    # (a neutral title: rule v10 unserves a row whose title states another window, offer_checks.window_conflict)
    tier, why, _ = judge(row={"title": "Happy hour: $5 drafts", "start_time": "15:00"})
    assert tier == "stated" and "hours_not_in_quote" in why, why
    tier, why, _ = judge(row={"days": [0, 1, 2, 3]})
    assert tier == "stated" and "days_not_in_quote" in why, why
    q = "happy hour tues-thurs 5-6; fri 3:30-6 & sat 3:30-5 $5 drafts"
    tier, why, _ = judge(quote=q, page=f"virginia's {q}", row={"title": "Happy hour: $5 drafts", "days": [1, 2, 3], "start_time": "17:00",
                                                              "end_time": "18:00"})
    assert tier == "stated" and "several_windows" in why, why


HEAD_Q = "$5 drafts, $6 wells and $7 house wines at the bar"


def _head(page_before, row=None, quote=HEAD_Q, after=" | our food menu changes weekly"):
    """judge() on a page where the quote sits under `page_before` (the heading)."""
    return judge(row=row, quote=quote, page=f"the gin mill 442 amsterdam ave (212) 555-0121 {page_before} {quote}{after}")


def test_schedule_recheck_never_promotes():
    """(review of #50) rule v3's page-schedule agreement is recorded but never promotes a row (its switch,
    ATLAS_TIER_V3_PROMOTE, was never set and was removed 2026-11-23)."""
    q = "happy hour mon - fri 4 - 7 pm (except holidays) $5 drafts"
    tier, why, f = judge(quote=q, page=f"the gin mill 442 amsterdam ave (212) 555-0121 {q} our menu")
    assert tier == "stated" and f["sched_page"] == "agree" and "days_not_in_quote" in why, (tier, why)
    # the conflict reason runs either way
    tier, why, f = _head("happy hour | monday - friday from 3 - 6pm.")
    assert tier == "stated" and "schedule_conflict" in why, why


def test_schedule_recheck_agrees_when_the_line_states_the_stored_schedule():
    # rule v3: the line states one window itself, read with a day reader that knows lists of short day names and
    # exceptions that are not days; the three schedule checks pass
    for q, row in (("bt happy hour sun, mon, tues, weds, thurs · 4-7pm - $12 glass of red, white or rose",
                    {"days": [0, 1, 2, 3, 6]}),
                   ("happy hour mon - fri 4 - 7 pm (except holidays) $5 drafts", None),
                   ("happy hour! monday - friday, 4pm to 7pm. $1 off drafts | $4 house wines | $3 wells", None)):
        tier, why, f = judge(row=row, quote=q, page=f"the gin mill 442 amsterdam ave (212) 555-0121 {q} our menu")
        assert f["sched_page"] == "agree", (q, tier, why, f.get("sched_detail"))
        assert f["sched_detail"]["days_from"] == "quote" == f["sched_detail"]["hours_from"]
    # (tightening after the first blind 60) a heading that agrees is recorded, never trusted
    tier, why, f = _head("happy hour | monday - friday from 4 - 7pm.")
    assert tier == "stated" and f["sched_detail"].get("why") == "heading_agrees_not_trusted", (why, f.get("sched_detail"))
    assert f["sched_detail"]["page_days"] == [0, 1, 2, 3, 4]
    # a line in a dated calendar is one date's listing
    q = "$2 tuesday! all sliders $2 each! $2 miller lite drafts! 04:00 pm - 07:00 pm"
    tier, why, f = judge(row={"days": [1]}, quote=q, page=f"the gin mill specials tuesday november 24th {q} "
                                                           "wednesday november 25th lunch prix fixe")
    assert tier == "stated" and f["sched_detail"].get("why") == "dated_listing", (why, f.get("sched_detail"))


def test_schedule_recheck_never_promotes_an_unclear_heading():
    cases = {
        "another start": ("happy hour | monday - friday from 3 - 7pm.", None),
        "another day set": ("happy hour | monday - thursday from 4 - 7pm.", None),
        "a list of windows": ("happy hour monday - thursday 11am - 2pm monday - friday 4pm - 7pm", None),
        "a date, not a weekday": ("specials friday november 20th 4pm - 7pm", {"days": [4]}),
        "opening hours": ("hours of operation monday - friday 4pm - 7pm", None),
        "days far from the time": ("monday - friday we pour local beer from our own taps, brewed here 4pm - 7pm", None),
        "a price between": ("monday - friday $3 oysters 4pm - 7pm", None),
        "nothing near": ("great food and drinks in the heart of the upper west side", None),
        "a lone day word": ("sun 4pm - 7pm", {"days": [6]}),
    }
    for name, (head, row) in cases.items():
        tier, why, f = _head(head, row=row)
        assert tier == "stated" and f["sched_page"] != "agree", (name, tier, why, f.get("sched_detail"))
    # the line's own day not under the heading's days: the time is another day's
    tier, why, f = _head("happy hour monday - thursday from 4pm to 7pm!", row={"days": [5]},
                         quote="saturday: $1 wings and half off whiskey and wine")
    assert tier == "stated" and f["sched_detail"].get("why") == "time_is_another_days", f.get("sched_detail")
    # an exception that names a day
    q = "happy hour 4 pm - 7 pm except sunday $5 drafts and $6 wells"
    tier, why, f = judge(row={"days": [0, 1, 2, 3, 4, 5]}, quote=q, page=f"the gin mill {q}")
    assert tier == "stated" and f["sched_page"] is None, f.get("sched_detail")
    # no stored start: nothing to check
    tier, why, f = _head("happy hour | monday - friday from 4 - 7pm.", row={"start_time": None, "end_time": None})
    assert tier == "stated" and f["sched_page"] is None
    # other clauses still hold: a multi-branch business stays stated
    q = "happy hour mon - fri 4 - 7 pm (except holidays) $5 drafts"
    tier, why, f = judge(quote=q, branch="brand_key", page=f"the gin mill 442 amsterdam ave {q}")
    assert tier == "stated" and "multi_branch" in why and f["sched_page"] == "agree", why


def test_schedule_recheck_flags_a_heading_that_states_another_schedule():
    tier, why, f = _head("happy hour | monday - friday from 3 - 6pm.")
    assert tier == "stated" and "schedule_conflict" in why and f["sched_page"] == "conflict", (why, f.get("sched_detail"))
    # the line itself states one schedule and the row another
    q = "happy hour from 3pm - 6pm daily! $5 drafts and $6 wells"
    tier, why, f = judge(row={"title": "Happy hour: $5 drafts", "days": [1, 2, 3, 4, 5, 6], "start_time": "15:00", "end_time": "18:00"}, quote=q,
                         page=f"the gin mill {q}")
    assert tier == "stated" and "schedule_conflict" in why, (why, f.get("sched_detail"))
    # backfill sends the page to the refresh's extraction once (page_watch.needs_extract), never the row's values
    con = store.connect()
    con.execute("DELETE FROM deals"); con.execute("DELETE FROM deal_tier"); con.commit()
    did = _put(con, quote=HEAD_Q)
    page = f"the gin mill 442 amsterdam ave (212) 555-0121 happy hour | monday - friday from 3 - 6pm. {HEAD_Q}" + PAD
    con.execute("INSERT OR REPLACE INTO page_watch (url, scope, owner, outcome, needs_extract) VALUES (?,?,?,?,0)",
                ("https://ginmill.example/", "venue", "node/1", "linked"))
    con.commit()
    pages = {"https://ginmill.example/": (page, "2026-11-20T04:00:00+00:00")}
    dry = T.backfill(con, pages=pages, fetch=False, dry_run=True)
    assert dry["schedule_conflict_pages"] == 1 and "schedule_conflict_queued" not in dry, dry
    assert con.execute("SELECT needs_extract FROM page_watch").fetchone()[0] == 0
    got = T.backfill(con, pages=pages, fetch=False)
    assert got["schedule_conflict_queued"] == 1, got
    assert con.execute("SELECT needs_extract FROM page_watch").fetchone()[0] == 1
    assert con.execute("SELECT start_time FROM deals WHERE deal_id=?", (did,)).fetchone()[0] == "16:00"
    con.execute("UPDATE page_watch SET needs_extract=0"); con.commit()
    again = T.backfill(con, pages=pages, fetch=False)
    assert again["schedule_conflict_pages"] == 0 and con.execute("SELECT needs_extract FROM page_watch").fetchone()[0] == 0
    # and a line that states the stored schedule itself does not promote on backfill
    q2 = "happy hour! monday - friday, 4pm to 7pm. $5 drafts, $6 wells and $7 house wines at the bar"
    con.execute("UPDATE evidence SET quote=? WHERE deal_id=?", (q2, did)); con.commit()
    pages = {"https://ginmill.example/": (f"the gin mill 442 amsterdam ave (212) 555-0121 {q2}" + PAD, "2026-11-20T04:00:00+00:00")}
    got = T.backfill(con, pages=pages, fetch=False)
    assert got["tiers"] == {"stated": 1} and "promoted_by_page_schedule" not in got, got


def test_dated_words_never_confirmed():
    q = "thanksgiving happy hour monday - friday 4pm - 7pm $5 drafts"
    tier, why, _ = judge(quote=q, page=f"the gin mill {q}")
    assert tier == "stated" and "dated_words" in why, why


def test_rule_v12_a_letter_spaced_quote_states_its_days_and_hours():
    """(2026-12-15, random-city eval, Baltimore evening) James Joyce Irish Pub's quote is a letter-spaced heading,
    "happy hour m o n d ay - f r i d ay • 4 - 7 p m b a r o n ly $5 beer": no schedule reader saw its days and hours,
    so the row carried days_not_in_quote, hours_not_in_quote and several_windows and was served "times not
    confirmed". The schedule checks read it with its words joined (tiers.unspaced)."""
    q = "happy hour m o n d ay - f r i d ay • 4 - 7 p m b a r o n ly $5 beer heavy seas blonde | kilkenny cream ale"
    assert T.unspaced(q).startswith("happy hour monday - friday • 4 - 7 pm baronly $5 beer")
    assert T.unspaced("a la carte $5 at 4 pm i am here") == "a la carte $5 at 4 pm i am here"
    assert T.unspaced(Q) == Q
    tier, why, f = judge(quote=q, page=PAGE.replace(Q, q))
    assert f["days_agree"] and f["hours_agree"] and f["one_window"], f
    assert not {"days_not_in_quote", "hours_not_in_quote", "several_windows"} & set(why), why
    assert tier == "confirmed", (tier, why)          # (this page states the venue's street and phone)


def test_no_page_and_menu_rows_are_stated():
    tier, why, _ = judge(page=None)
    assert (tier, why) == ("stated", ["no_page"])
    tier, why, _ = judge(tags={"basis": ["menu_price"]})
    assert tier == "stated" and "menu_row" in why


def _put(con, vid="node/1", title=HH["title"], quote=Q, deal_type="happy_hour"):
    con.execute("INSERT OR REPLACE INTO venues (venue_id,name,norm_name,amenity,lat,lon,cell,website,addr,source) VALUES "
                "(?,?,?,?,?,?,?,?,?,'osm')", (vid, VENUE["name"], store.norm(VENUE["name"]), "bar", VENUE["lat"], VENUE["lon"],
                                              store.cell_of(VENUE["lat"], VENUE["lon"]), VENUE["website"], VENUE["addr"]))
    did = store.upsert_deal(con, {"scope": "venue", "venue_id": vid, "title": title, "deal_type": deal_type,
                                  "days": HH["days"], "start_time": "16:00", "end_time": "19:00", "trust": "confirmed"},
                            {"daypart": ["happy_hour"], "category": ["drinks"], "basis": ["time_limited"]},
                            [{"url": "https://ginmill.example/", "kind": "venue_site", "quote": quote, "page_confirmed": 1}])
    con.commit()
    return did


def test_backfill_writes_one_tier_per_row_and_is_idempotent():
    con = store.connect()
    did = _put(con)
    pages = {"https://ginmill.example/": (PAGE, "2026-11-19T04:00:00+00:00")}
    got = T.backfill(con, pages=pages, fetch=False)
    assert got["tiers"].get("confirmed") == 1, got
    t = T.load(con, [did], now=TODAY)[did]
    assert t["tier"] == "confirmed" and t["page_checked"].startswith("2026-11-19")
    again = T.backfill(con, pages=pages, fetch=False, dry_run=True, save_pages=str(TMP / "pages.sqlite"))
    assert again["changed"] == 0 and again["saved_pages"] == 1
    import sqlite3
    assert sqlite3.connect(TMP / "pages.sqlite").execute("SELECT url, at FROM page").fetchall() == \
        [("https://ginmill.example/", "2026-11-19T04:00:00+00:00")]
    # a page that cannot be read leaves the tier as it is
    assert T.backfill(con, pages={}, fetch=False)["unread"] == 1 and T.load(con, [did], now=TODAY)[did]["tier"] == "confirmed"
    # ingest / revalidate path: one row, its page text
    assert T.tier_deal(con, did, "nothing about drinks here" + PAD) == "unserved"
    assert T.tier_deal(con, did, None) is None and T.load(con, [did])[did]["tier"] == "unserved"
    # (review of #44) a page that did not load for us (a few words: a script-rendered site) is unread: never unserved
    assert T.tier_deal(con, did, "home | the gin mill") == "stated"
    assert con.execute("SELECT reasons FROM deal_tier WHERE deal_id=?", (did,)).fetchone()[0] == "thin_page"
    # a row tiered with no page read carries no checked date
    con.execute("DELETE FROM deal_tier WHERE deal_id=?", (did,))
    assert T.tier_deal(con, did, None) == "stated" and T.load(con, [did])[did]["page_checked"] is None


def test_confirmed_decays_to_stated_after_30_days_unread():
    con = store.connect()
    con.execute("DELETE FROM deals"); con.execute("DELETE FROM deal_tier"); con.commit()
    did = _put(con)
    T.write(con, did, "confirmed", [], {}, "https://ginmill.example/", "2026-10-10T04:00:00+00:00")
    con.commit()
    assert T.load(con, [did], now="2026-11-05T00:00:00Z")[did]["tier"] == "confirmed"
    t = T.load(con, [did], now="2026-11-20T00:00:00+00:00")[did]
    assert t["tier"] == "stated" and t["stale"] and t["page_checked"].startswith("2026-10-10"), t
    T.write(con, did, "confirmed", [], {}, "https://ginmill.example/", None)     # never dated: never "confirmed"
    assert T.load(con, [did])[did]["tier"] == "stated"


def test_end_only_and_all_day_schedules_in_the_quote():
    q = "weekly drink specials: $6 well drinks, beer, and wine on weekdays until 8pm."
    tier, why, f = judge(row={"start_time": None, "end_time": "20:00"}, quote=q, page=f"the gin mill 442 amsterdam ave {q}")
    assert tier == "confirmed" and f["end_only"], (tier, why)
    tier, why, _ = judge(row={"start_time": None, "end_time": "21:00"}, quote=q, page=f"the gin mill 442 amsterdam ave {q}")
    assert tier == "stated" and "hours_not_in_quote" in why
    q = "$4 wells $5 drafts monday - friday all day."
    tier, why, f = judge(row={"start_time": None, "end_time": None}, quote=q, page=f"the gin mill 442 amsterdam ave {q}")
    assert tier == "confirmed" and f["all_day"], (tier, why)
    tier, why, _ = judge(row={"title": "Happy hour: $5 drafts", "start_time": "12:00", "end_time": "21:00"}, quote=q,
                         page=f"the gin mill 442 amsterdam ave {q}")
    assert tier == "stated" and "hours_not_in_quote" in why


def test_group_and_seasonal_offers_never_confirmed():
    q = "on thursday nights, all burgers are 50% off with a basket and drink at any of our locations til 8 pm."
    tier, why, _ = judge(row={"days": [3], "start_time": None, "end_time": "20:00"}, quote=q, page=f"burgers {q}")
    assert tier == "stated" and "group_offer" in why, why
    page = f"our fall weeknight specials will end at thanksgiving. {Q}"
    tier, why, _ = judge(page=page)
    assert tier == "stated" and "seasonal" in why, why


# ---------------------------------------------------------------- serving
def _row(did, tier, chain=False, at="on_now", group=None, **kw):
    return {"deal_id": did, "serve_tier": tier, "scope": "brand" if chain else "venue", "at_status": at, "group": group, **kw}


def test_stated_never_leads_over_confirmed_or_chain():
    rows = [_row("s1", "stated"), _row("s2", "stated"), _row("c1", "confirmed", at="later_today"), _row("x", None)]
    assert [r["deal_id"] for r in S.tier_lead(rows)] == ["c1", "s1", "s2", "x"]
    rows = [_row("s1", "stated"), _row("b1", None, chain=True)]
    assert [r["deal_id"] for r in S.tier_lead(rows)] == ["b1", "s1"]
    # an uncertain chain offer, a third party's report, another day's row: none takes the lead
    rows = [_row("s1", "stated"), _row("u", None, chain=True, offer={"status": "uncertain"}),
            _row("t", None, chain=True, third_party=True), _row("o", "confirmed", at="other_day")]
    assert S.tier_lead(rows)[0]["deal_id"] == "s1"
    # a confirmed row already first, or the venue the ask named, keeps its place
    rows = [_row("c1", "confirmed"), _row("s1", "stated")]
    assert S.tier_lead(rows) == rows
    rows = [_row("s1", "stated", rank_tier=0), _row("c1", "confirmed")]
    assert S.tier_lead(rows)[0]["deal_id"] == "s1"


def test_panel_v1_an_offer_for_a_group_never_leads_one_persons_answer():
    """(2026-11-21, panel v1) Pizza Hut's two-pizza box and Popeyes' 6-piece led one person's asks because nothing else
    answered. tier_lead never lifts one over a one-person row, and party_out moves them to the alternatives when they
    would still come first."""
    box = _row("b1", None, chain=True, _for_group=True)
    rows = [_row("s1", "stated"), box]
    assert [r["deal_id"] for r in S.tier_lead(rows)] == ["s1", "b1"], "a group's offer fits one person worse"
    assert [r["deal_id"] for r in S.tier_lead([_row("s1", "stated"), _row("b2", None, chain=True)])] == ["b2", "s1"]
    ranked, chains, moved = S.party_out([box, _row("b3", None, chain=True, _for_group=True)], [])
    assert ranked == [] and chains == [] and [m["deal_id"] for m in moved] == ["b1", "b3"]
    # best mode: the lead may be in `chains`
    ranked, chains, moved = S.party_out([], [box])
    assert chains == [] and [m["deal_id"] for m in moved] == ["b1"]
    # a one-person row first: nothing moves (the rankers already put the group's offer after it, labelled)
    rows = [_row("s1", "stated"), box]
    assert S.party_out(rows, []) == (rows, [], [])


def test_fit_to_the_ask_comes_before_trust():
    """(review of #44) the row moved over a stated head must fit the ask at least as well, and when it fits only as
    well, not be past a ten-minute walk while the head is within one."""
    near = lambda did, tier, d, rt=2, tf=1.0, inf=1.0, **kw: _row(did, tier, rank_tier=rt, _dist=d,  # noqa: E731
                                                                  why={"time_fit": tf, "intent_fit": inf}, **kw)
    # a 2 km generic chain offer never leads a 150 m bar whose site states the asked happy hour
    rows = [near("s1", "stated", 150, rt=1), near("b1", None, 2000, chain=True, tf=0.8)]
    assert S.tier_lead(rows)[0]["deal_id"] == "s1"
    rows = [near("s1", "stated", 150, rt=2, tf=0.8), near("b1", None, 2000, chain=True, tf=0.8)]
    assert S.tier_lead(rows)[0]["deal_id"] == "s1"
    # ... nor does a walkable chain offer lead a walkable local row on now by its stated hours (the near tier)
    rows = [near("s1", "stated", 150, rt=1), near("b1", None, 300, chain=True, tf=0.8)]
    assert S.tier_lead(rows)[0]["deal_id"] == "s1"
    # a walkable chain offer that fits as well does (its time fit is always "hours not listed")
    rows = [near("s1", "stated", 150, rt=2), near("b1", None, 300, chain=True, tf=0.8)]
    assert S.tier_lead(rows)[0]["deal_id"] == "b1"
    # a confirmed row not yet on (a later tier), or with a worse time fit, or not the asked kind: the stated head stays
    assert S.tier_lead([near("s1", "stated", 300), near("c1", "confirmed", 400, rt=5)])[0]["deal_id"] == "s1"
    assert S.tier_lead([near("s1", "stated", 300), near("c1", "confirmed", 400, tf=0.8)])[0]["deal_id"] == "s1"
    assert S.tier_lead([near("s1", "stated", 300), near("c1", "confirmed", 400, dtype_note="not half price")])[0][
        "deal_id"] == "s1"
    # equal fit: trust decides within a walk (the near tier counts as the now tier between local rows), not past it
    assert S.tier_lead([near("s1", "stated", 190, rt=1), near("c1", "confirmed", 720)])[0]["deal_id"] == "c1"
    assert S.tier_lead([near("s1", "stated", 360, rt=1), near("c1", "confirmed", 1170)])[0]["deal_id"] == "s1"
    # a better fit leads from anywhere: a lunch prix fixe at 19:00 (time fit 0.8) loses to a dinner deal 970 m away
    assert S.tier_lead([near("s1", "stated", 170, tf=0.8), near("c1", "confirmed", 970)])[0]["deal_id"] == "c1"


def _shaped(tier, src="page", when=None, **kw):
    d = {"deal_id": "abc12345", "title": "Happy hour: $5 drafts", "scope": "venue", "trust": "confirmed",
         "venue": {**VENUE, "distance_m": 240}, "when": when or {"text": "on now until 7pm", "status": "on_now",
                                                                 "minutes": 90, "schedule": "Mon-Fri 4-7pm"},
         "why": {"value": 0.6}, "score": 0.6, "serve_tier": tier, "page_checked": "2026-11-19T04:00:00+00:00",
         "tier_src": src, "evidence": [{"url": "https://ginmill.example/", "page_confirmed": 1, "kind": "venue_site"}], **kw}
    return d, S._shape(d, d["evidence"], {}, tz=None)


def test_wording_per_tier():
    raw, d = _shaped("confirmed")
    assert d["tier"] == "confirmed" and d["page_checked"] == "2026-11-19" and d["when"]["status"] == "on_now"
    assert d["trust_label"] == "Per the bar's site, checked Nov 19"
    one = S._one(d, raw, "America/New_York", True)
    assert one.startswith("Happy hour: $5 drafts at The Gin Mill (on now until 7pm") and "per the bar's site, checked Nov 19" in one
    raw, d = _shaped("stated")
    assert d["tier"] == "stated" and d["when"]["status"] == "unconfirmed" and d["when"]["window"] == "now"
    # (2026-12-21, owner: plain wording) the page's hours are said; the machine fields still tell the tier
    assert d["when"]["text"] == "on now until 7pm" and d["when"]["hedged"] is True, d["when"]
    assert "schedule" not in d["when"] and "minutes" not in d["when"]
    one = S._one(d, raw, "America/New_York", True)
    assert one.startswith("Happy hour: $5 drafts at The Gin Mill (on now until 7pm") and "confirmed" not in one, one
    raw, d = _shaped("stated", title="Sunday-Thursday bar menu: $9 mini burgers")      # a day keeps its capital
    assert "Sunday-Thursday bar menu: $9 mini burgers at The Gin Mill" in S._one(d, raw, "America/New_York", True)


def test_panel53_a_lead_listed_for_later_says_when():
    """(2026-11-23 panel baseline: The Trestle Inn's 10-11pm late-night happy hour was served at 4:30pm, bar closed,
    as "times not confirmed") a stated row whose listed hours are later that day says so, with the hours."""
    raw, d = _shaped("stated", when={"text": "later today, 10-11pm", "status": "later_today", "minutes": 330,
                                     "schedule": "Thu-Sat 10-11pm"})
    assert d["when"]["window"] == "later" and d["when"]["status"] == "unconfirmed"
    assert d["when"]["text"].startswith("later today, 10-11pm"), d["when"]
    one = S._one(d, raw, "America/New_York", True)
    assert "later today, 10-11pm" in one and "on now" not in one, one
    raw, d = _shaped("stated")                              # listed for now
    assert d["when"]["text"] == "on now until 7pm"


def test_wedge_a_lead_that_starts_soon_says_its_listed_start():
    """(2026-12-15, NYC wedge eval) Blue Pearl's Mon-Fri 5-7pm social hour, asked at 3:35pm, was served as "times not
    confirmed" and both blind readers judged it not on. A stated row whose stored start is still ahead says it."""
    soon = {"text": "starts at 5pm, until 7pm", "status": "starts_soon", "minutes": 85, "schedule": "Mon-Fri 5-7pm"}
    raw, d = _shaped("stated", when=dict(soon), start_time="17:00", end_time="19:00")
    w = d["when"]
    assert w["status"] == "unconfirmed" and w["hedged"] and w["window"] == "later", w
    assert w["text"].startswith("starts at 5pm, until 7pm"), w
    assert w["schedule"] == "Mon-Fri 5-7pm" and "minutes" not in w
    one = S._one(d, raw, "America/New_York", True)
    assert "starts at 5pm" in one and "on now" not in one, one
    # no stored start (an end only, the start assumed from opening hours): no schedule field
    raw, d = _shaped("stated", when=dict(soon), end_time="19:00")
    assert "not confirmed" not in d["when"]["text"] and "schedule" not in d["when"]
    # a confirmed row is untouched
    raw, d = _shaped("confirmed", when=dict(soon), start_time="17:00", end_time="19:00")
    assert d["when"]["status"] == "starts_soon" and d["when"]["text"] == "starts at 5pm, until 7pm"


OSETRA = ("happy hour menu at osetra the fishhouse san diego open daily at 4:00pm | happy hour | call (619) 555-0120 "
          "happy hour & tapas from 4:00pm to 6:30pm | daily live music from 9:00pm to 12:00am | friday & saturday late "
          "night happy hour from 9:00pm to 12:00am | sunday-thursday download our happy hour menu (pdf) download our "
          "late happy hour menu (pdf) connect with us")


def test_panel57_the_one_row_layout_rules_are_owner_decisions_now():
    """(panel 57) Rule v6's days-printed-after-the-time (Osetra) and live-music-slot (Tori Bar) rules fired on one row
    each on the whole copy; they are owner decisions now (`jobs deal-override ... unserved`, tests/atlas/
    test_overrides.py). The rows are judged by the general checks alone: never unserved by a layout reason."""
    row = {"title": "Late night happy hour Fri & Sat 9:00pm-12:00am", "days": [4, 5], "start_time": "21:00",
           "end_time": "00:00"}
    tier, why, f = judge(row=row, quote="friday & saturday late night happy hour from 9:00pm to 12:00am", page=OSETRA)
    assert "days_after_quote" not in why and "days_after_quote" not in f, (tier, why)
    page = ("happy hour | join us for happy hour now - tori bar live music every fri & sat, 7-11pm // nov cocktail of the "
            "month: otsukimi ($13 during happy hour) skip to content happy hour. monday - saturday, 4-6pm hand rolls $7.50")
    row = {"title": "November cocktail of the month: otsukimi $13 during happy hour", "days": [0, 1, 2, 3, 4, 5],
           "start_time": "19:00", "end_time": "23:00"}
    tier, why, f = judge(row=row, quote="nov cocktail of the month: otsukimi ($13 during happy hour)", page=page)
    assert "event_slot" not in why and "event_slot" not in f, (tier, why)


def test_panel53_a_page_about_another_business_is_unserved():
    """(Santo Brúklin, 2026-11-23) its happy hour was read off todosossantos.nyc/restaurant/tgi-fridays/..., a blog
    post about TGI Fridays' menu. A chain's name as a path segment, not the venue's own name: unserved. A one-word
    name ("chinatown" in a restaurant's own branch page) is not read so; a chain's own branch page is its own."""
    T._BRAND_SLUGS = {"tgifridays", "fiveguys"}
    try:
        assert T.other_business_page("https://todosossantos.nyc/restaurant/tgi-fridays/tgi-friday-happy-hour-menu-2/",
                                     "Santo Brúklin")
        assert not T.other_business_page("https://www.tgifridays.com/locations/tgi-fridays/new-york", "TGI Fridays")
        assert not T.other_business_page("https://www.pekingduckhousenyc.com/chinatown", "Peking Duck House")
        # (review of #56) with the page text, the page must be about that chain: "penn-station" is Penn Station Subs
        # and a NYC station; a bar's own branch page names the bar, not the sandwich chain
        T._BRAND_SLUGS = {"tgifridays", "fiveguys", "pennstation"}
        assert not T.other_business_page("https://www.examplebar.com/locations/penn-station/", "Example Bar",
                                         "example bar penn station. example bar happy hour 4-7pm at example bar")
        assert T.other_business_page("https://todosossantos.nyc/restaurant/tgi-fridays/menu/", "Santo Brúklin",
                                     "tgi fridays happy hour menu. tgi fridays offers ... at tgi fridays")
        T._BRAND_SLUGS = {"tgifridays", "fiveguys"}
        ev = [{"url": "https://todosossantos.nyc/restaurant/tgi-fridays/menu/", "quote": Q, "kind": "venue_site",
               "page_confirmed": 1}]
        tgi = "tgi fridays happy hour menu by a blogger. tgi fridays " + PAGE
        tier, why, _f = T.judge(HH, {"basis": ["time_limited"]}, ev, {**VENUE, "name": "Santo Brúklin"}, tgi + PAD, None, TODAY)
        assert tier == "unserved" and "other_business_page" in why, (tier, why)
    finally:
        T._BRAND_SLUGS = None


def test_summary_leads_with_the_best_stated_rows():
    leads = []
    for i in range(3):
        raw, d = _shaped("stated", deal_id=f"s{i}")
        d["venue"]["name"] = f"Bar {i}"
        d["rank_tier"] = 2
        leads.append((raw, d))
    raws = {d["id"]: raw for raw, d in leads}
    cov = {"status": "fresh", "searched_at": "2026-11-19T00:00:00+00:00"}
    say = S._say([d for _r, d in leads], [], raws, cov, "Testville", {"dayparts": ["happy_hour"]}, 1600, False,
                 "America/New_York", local_known=20, on_total=0)
    assert say.startswith("Happy hour: $5 drafts at Bar 0 (on now until 7pm"), say
    assert "Bar 1 (on now until 7pm" in say and "confirmed" not in say and "check before" not in say, say


def test_unserved_rows_are_never_read():
    con = store.connect()
    con.execute("DELETE FROM deals"); con.execute("DELETE FROM deal_tier"); con.commit()
    did = _put(con)
    T.tier_deal(con, did, PAGE)
    con.commit()
    _v, deals = S._read_graph(VENUE["lat"], VENUE["lon"], 500)
    assert [d["deal_id"] for d in deals] == [did] and deals[0]["serve_tier"] == "confirmed"
    T.write(con, did, "unserved", ["quote_not_on_page"], {}, None, None)
    con.commit()
    _v, deals = S._read_graph(VENUE["lat"], VENUE["lon"], 500)
    assert deals == []


# ---- rule v4: venue identity (DECISIONS.md "Venue identity before confirmed")
def _ident(pages, **ctx):
    return T.site_identity({**VENUE, "phone": "(212) 555-0121"}, pages, {"phones": ["2125550121"], **ctx})


def test_identity_matches_on_street_or_phone_however_printed():
    for page in ("visit us at 442 amsterdam ave., new york", "call +1 212.555.0121 for tables", "tel 2125550121",
                 "442 amsterdam avenue | open late"):
        assert _ident([("https://ginmill.example/", page)])["identity"] == "matches", page
    # unit / suite ignored; another house number or another street is not the venue
    assert T.street_on("442 amsterdam ave suite 2, new york", "442 Amsterdam Avenue, Suite 2")
    assert not T.street_on("444 amsterdam ave", "442 Amsterdam Avenue")
    assert not T.phone_on("call 212-555-0122", ["2125550121"]) and not T.phone_on("$212 555 0121", ["2125550121"])
    assert T.street_on("221 hwy 101, solana beach", "221 Highway 101")
    assert T.phones_of("+1 (619) 555-0101", "6195550101", "555-0101") == ["6195550101"]


def test_identity_from_the_sites_saved_pages_and_json_ld():
    home = ("https://ginmill.example/", "the gin mill | 442 amsterdam ave, new york, ny 10024")
    menu = ("https://ginmill.example/menu", "burgers $14 fries $6")
    sig = _ident([menu, home])
    assert sig["identity"] == "matches" and sig["matched"] == ["https://ginmill.example/"], sig
    assert _ident([menu])["identity"] == "unknown" and _ident([menu])["why"] == "no_home_or_contact_page_saved"
    assert _ident([("https://ginmill.example/", "burgers $14")])["why"] == "not_stated"
    raw = ('<html><script type="application/ld+json">{"@type":"BarOrPub","address":{"streetAddress":"442 Amsterdam '
           'Ave","addressLocality":"New York","addressRegion":"NY","postalCode":"10024"},"telephone":"+12125550121"}'
           '</script><body>burgers</body></html>')
    ld = T.ld_contact(raw)
    assert "442 amsterdam ave" in ld and "+12125550121" in ld, ld
    assert _ident([("https://ginmill.example/menu", "burgers $14 fries $6" + T.LD_MARK + ld)])["identity"] == "matches"
    # the quote checks never read the JSON-LD part
    tier, why, f = judge(page=f"the gin mill {Q} trivia" + T.LD_MARK + ld)
    assert tier == "confirmed" and f["n_zips"] == 0 and f["identity"] == "matches", (tier, why)


def test_identity_contradicts_another_area_or_another_stored_venue():
    santa_cruz = ("https://gildas.example/", "gilda's on the wharf 37 municipal wharf, santa cruz, ca 95060 (831) 555-0120")
    sig = _ident([santa_cruz], area_zips=["10024", "10025", "10023"])
    assert (sig["identity"], sig["why"]) == ("contradicts", "other_area"), sig
    # the venue's own street anywhere on the site wins over another area's ZIP
    assert _ident([santa_cruz, ("https://gildas.example/", "442 amsterdam ave")], area_zips=["10024"])["identity"] \
        == "matches"
    # another stored venue that lists the same site: the site prints that venue's street, not this one's
    sig = _ident([("https://native.example/", "native lounge 911 broadway, brooklyn")],
                 others=[{"venue_id": "node/9", "addr": "911 Broadway", "phones": []}])
    assert (sig["identity"], sig["why"]) == ("contradicts", "other_venue"), sig
    # judged with that site reading: unserved (not even a lead)
    tier, why, _ = T.judge(HH, {"basis": ["time_limited"]},
                           [{"url": "https://gildas.example/", "quote": Q, "kind": "venue_site", "page_confirmed": 1}],
                           VENUE, f"gilda's {Q} santa cruz, ca 95060" + PAD, None, TODAY,
                           ident=_ident([santa_cruz], area_zips=["10024", "10025", "10023"]))
    assert tier == "unserved" and "site_contradicts" in why, (tier, why)
    # (rule v5, review of #51) a thin area list (under AREA_ZIPS_MIN ZIPs within 3 km) never makes "another area":
    # a brand's site printing its other branches' ZIPs, or a neighbouring borough's, is not another business's site
    sig = _ident([santa_cruz], area_zips=["10024", "10025"])
    assert sig["identity"] == "unknown" and not sig["other_area"], sig


def test_identity_multi_location_needs_this_branch_named():
    two = "our bars: 442 amsterdam ave, new york, ny 10024 | 12 main st, hoboken, nj 07030"
    sig = _ident([("https://ginmill.example/", two)], streets={"amsterdam ave", "main st"})
    assert sig["identity"] == "multi_location" and sig["max_addrs"] == 2, sig
    ev = [{"url": "https://ginmill.example/hh", "quote": Q, "kind": "venue_site", "page_confirmed": 1}]
    # the happy-hour page names no branch: stated
    tier, why, _ = T.judge(HH, {"basis": ["time_limited"]}, ev, VENUE, f"drinks {Q} trivia" + PAD, None, TODAY, ident=sig)
    assert tier == "stated" and "identity_multi_location" in why, (tier, why)
    # the block around the quote names this branch's street, or its neighbourhood: confirmed
    tier, why, _ = T.judge(HH, {"basis": ["time_limited"]}, ev, VENUE, f"upper west side | {Q} | 442 amsterdam ave" + PAD,
                           None, TODAY, ident=sig)
    assert tier == "confirmed", (tier, why)
    tier, why, _ = T.judge(HH, {"basis": ["time_limited"]}, ev, VENUE, f"our upper west side bar: {Q}" + PAD, None, TODAY,
                           ident={**sig, "near": ["upper west side"]})
    assert tier == "confirmed", (tier, why)
    # a menu line is not a second address
    assert T.page_addrs("negroni 16 negroni st-germain, ny 10024 (212) 555-0100", streets={"amsterdam ave"}) == {}
    assert len(T.page_addrs("2 eggs your way $14 | 548 central ave, st. petersburg, fl 33701")) == 1


def test_identity_unknown_never_confirmed_and_placed_address_matches():
    tier, why, f = judge(page=f"the gin mill drinks {Q} trivia tuesdays")
    assert tier == "stated" and "identity_unknown" in why and f["identity"] == "unknown", (tier, why)
    # the map's address is another spelling of the corner: the site's one address placed at the venue's point
    page = ("https://olea.example/", "olea 171 lafayette ave, brooklyn, ny 11238")
    sig = T.site_identity({**VENUE, "addr": "327 Adelphi Street"}, [page], {"phones": [], "place": lambda a: a.startswith("171")})
    assert sig["identity"] == "matches" and sig["matched"] == ["placed:171 lafayette ave"], sig
    sig = T.site_identity({**VENUE, "addr": "327 Adelphi Street"}, [page], {"phones": [], "place": lambda a: False})
    assert sig["identity"] == "unknown", sig


def test_backfill_stores_identity_and_counts_suspect_joins():
    con = store.connect()
    con.execute("DELETE FROM deals"); con.execute("DELETE FROM deal_tier"); con.commit()
    did = _put(con)
    pages = {"https://ginmill.example/": (f"the gin mill {Q} santa cruz, ca 95060" + PAD, "2026-11-20T04:00:00+00:00"),
             "https://ginmill.example/contact": ("find us: 37 municipal wharf, santa cruz, ca 95060" + PAD,
                                                 "2026-11-20T04:00:00+00:00")}
    # (rule v5: "another area" needs AREA_ZIPS_MIN ZIPs known near the venue)
    for i, (lat, lon, a) in enumerate([(40.7840, -73.9770, "100 West 82nd Street, New York, NY 10024"),
                                       (40.7800, -73.9800, "200 West 79th Street, New York, NY 10023"),
                                       (40.7890, -73.9740, "300 West 86th Street, New York, NY 10025")]):
        con.execute("INSERT OR REPLACE INTO venues (venue_id,name,norm_name,amenity,lat,lon,cell,addr,source) VALUES "
                    "(?,'Other','other','bar',?,?,?,?,'osm')", (f"node/{i + 2}", lat, lon, store.cell_of(lat, lon), a))
    con.commit()
    got = T.backfill(con, pages=pages, fetch=False)
    assert got["tiers"] == {"unserved": 1} and got["identity"] == {"contradicts": 1}, got
    assert got["websites_elsewhere"] == 1, got
    r = con.execute("SELECT identity, why, site_elsewhere FROM venue_site_identity WHERE venue_id='node/1'").fetchone()
    assert tuple(r) == ("contradicts", "other_area", 1), tuple(r)
    # ingest reads the stored site identity with the page it just read
    assert T.tier_deal(con, did, f"the gin mill {Q}" + PAD) == "unserved"
    # ... and a page that now states the venue's own street outweighs the stored contradiction
    assert T.tier_deal(con, did, f"the gin mill 442 amsterdam ave {Q}" + PAD) == "confirmed"
    con.execute("DELETE FROM venue_site_identity"); con.commit()


def test_a_leftover_osm_lead_is_never_served():
    """(2026-11-23) the OpenStreetMap happy-hours lead feature was removed (it was never served: ATLAS_OSM_LEADS was
    never set); a row left from it (tier src 'osm') stays out of every answer until `jobs housekeep` expires it, and
    `jobs tiers` never re-judges it."""
    con = store.connect()
    con.execute("DELETE FROM deals"); con.execute("DELETE FROM deal_tier"); con.commit()
    did = _put(con, vid="node/1")
    con.execute("UPDATE deals SET found_by=? WHERE deal_id=?", (T.OSM_FOUND_BY, did))
    T.write(con, did, "stated", ["osm"], {}, "https://www.openstreetmap.org/node/1", "2026-11-17", src="osm")
    con.commit()
    assert S._read_graph(VENUE["lat"], VENUE["lon"], 500)[1] == []
    assert T.tier_deal(con, did, PAGE) is None
    assert T.backfill(con, pages={}, fetch=False, dry_run=True)["tiers"] == {}


def test_identity_ctx_reads_the_cached_site_index_not_a_like_scan():
    # (2026-12-11, morning refresh at half yesterday's pace) tier_deal ran identity_ctx's `website LIKE '%dom%'` scan
    # once per venue tiered (~0.1 s each on the live store, every carried deal's venue every morning). It now reads
    # site_index_cached: the same other branches, rebuilt when a venue or website fact is added
    con = store.connect()

    def put(vid, lat, lon, site="https://twobranch.example/menu", addr=None):
        con.execute("INSERT OR REPLACE INTO venues (venue_id,name,norm_name,amenity,lat,lon,cell,website,addr,source) "
                    "VALUES (?,?,?,?,?,?,?,?,?,'osm')", (vid, "Two Branch", "two branch", "bar", lat, lon,
                                                        store.cell_of(lat, lon), site, addr or f"{vid} main st"))
        con.commit()
        return {"venue_id": vid, "name": "Two Branch", "lat": lat, "lon": lon, "website": site,
                "addr": addr or f"{vid} main st"}
    a = put("node/tb1", 40.70, -74.00)
    put("node/tb2", 34.05, -118.25)
    site = T.site_key("https://twobranch.example/menu")
    sql = []
    con.set_trace_callback(sql.append)
    try:
        got = T.identity_ctx(con, a, site, T.site_index_cached(con))
        T.identity_ctx(con, a, site, T.site_index_cached(con))
    finally:
        con.set_trace_callback(None)
    assert not [q for q in sql if "LIKE" in q and "website" in q], sql
    assert got["others"] == T.identity_ctx(con, a, site)["others"] and len(got["others"]) == 1, got["others"]
    # a branch stored since the index was built is seen at once (the venues' largest rowid moved)
    put("node/tb3", 41.88, -87.63)
    assert len(T.identity_ctx(con, a, site, T.site_index_cached(con))["others"]) == 2
    # and a website fact too
    con.execute("INSERT INTO venue_facts (venue_id, field, value, layer) VALUES ('node/1', 'website', "
                "'https://twobranch.example/', 'test')")
    con.commit()
    assert len(T.identity_ctx(con, a, site, T.site_index_cached(con))["others"]) == 3
    for vid in ("node/tb1", "node/tb2", "node/tb3"):
        con.execute("DELETE FROM venues WHERE venue_id=?", (vid,))
    con.execute("DELETE FROM venue_facts WHERE layer='test'")
    con.commit()


def test_the_site_index_reads_only_the_rows_added_since():
    """(2026-12-21) beside a map load every tiered row built the whole site index again. Added venues and website facts
    are read alone: the same index as a full build, the dict other threads hold unchanged; rows gone at the end of the
    table (a tile taken back) still mean a full build."""
    con = store.connect()
    same = lambda d: {k: sorted(map(tuple, v)) for k, v in d.items() if v}     # noqa: E731
    put = lambda vid, site: con.execute("INSERT OR REPLACE INTO venues (venue_id, name, addr, lat, lon, cell, website) "    # noqa: E731
                                        "VALUES (?,?,?,40,-73,'c',?)", (vid, vid, "1 Main St", site))
    put("node/ix1", "https://ixa.example/")
    con.commit()
    T._SIDX.clear()
    built, real = [], T.site_index
    T.site_index = lambda c: built.append(1) or real(c)
    try:
        first = T.site_index_cached(con)
        held = same(first)
        put("node/ix2", "https://ixa.example/menu")
        put("node/ix3", "https://ixb.example/")
        put("node/ix4", None)
        con.execute("INSERT INTO venue_facts (venue_id, field, value, layer) VALUES ('node/ix4','website','https://ixa.example','ix')")
        put("node/ix1", "https://ixa.example/")         # replaced: the same venue once
        got = T.site_index_cached(con)
        assert built == [1] and same(got) == same(real(con)) and same(first) == held != same(got)
        assert T.site_index_cached(con) is got
        con.execute("DELETE FROM venues WHERE venue_id IN ('node/ix1','node/ix3')")
        assert same(T.site_index_cached(con)) == same(real(con)) and built == [1, 1]
    finally:
        T.site_index = real
        con.execute("DELETE FROM venue_facts WHERE layer='ix'")
        con.execute("DELETE FROM venues WHERE venue_id LIKE 'node/ix%'")
        con.commit()
        T._SIDX.clear()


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
