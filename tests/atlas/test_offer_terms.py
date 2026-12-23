"""Offline tests for "Dated, weekday and channel terms at the write point" (2026-12-06, terms2; atlas/offer_terms.py,
writer.write_local's step, `jobs offer-terms`; docs/DECISIONS.md).

Fixture pages are invented (venues, offers and prices made up, shaped like the 12-06 gate's rows); dates are fixed
(2031). No network (sockets refused), no model. Own temporary DB.

    .venv/bin/python tests/atlas/test_offer_terms.py
"""
import _nomodel  # noqa: F401  first: no test reaches a model (tests/atlas/_nomodel.py)
import json
import os
import sys
import tempfile
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TMP = Path(tempfile.mkdtemp(prefix="atlas_offerterms_"))
os.environ["DEALFINDER_ATLAS_DB"] = str(TMP / "atlas0.db")
os.environ["ATLAS_REST_FILE"] = str(TMP / "rests.json")
os.environ["ATLAS_OSM_EXTRACT"] = "0"
os.environ.pop("DEALFINDER_PUBLIC", None)
os.environ["ATLAS_OFFER_TERMS"] = "1"          # (the write point's tests; the default is off)
sys.path.insert(0, str(ROOT))

import socket  # noqa: E402


def _no_socket(*a, **k):
    raise OSError("no network in tests")


socket.create_connection = _no_socket

from dealfinder.atlas import offer_terms as OT, store, writer  # noqa: E402

READ = date(2031, 11, 28)
SITE = "https://kettle.test/"
_n = [0]


def fresh_db():
    _n[0] += 1
    store.DB = TMP / f"atlas{_n[0]}.db"
    con = store.connect()
    con.execute("INSERT INTO venues (venue_id, name, norm_name, amenity, lat, lon, cell, website, addr, source) VALUES "
                "('node/7', 'The Copper Kettle', 'copper kettle', 'bar', 40.7845, -73.9775, ?, ?, '100 Main St', 'osm')",
                (store.cell_of(40.7845, -73.9775), SITE))
    con.commit()
    return con


def R(title, summary=None, days=None, channel="in_store", **kw):
    return {"title": title, "summary": summary or title, "days": days, "channel": channel, "valid_from": None,
            "valid_to": None, **kw}


# ------------------------------------------------------------------------------------------------ over
def _over(quote, title="Free shot, half off bottles, bbq, $3 polish sausage, pizza, wine, kids eat free, $18 flights",
          first=date(2026, 11, 28), read=date(2026, 12, 22), **kw):
    g = OT.over_of(R(title, **kw), [quote] if isinstance(quote, str) else quote, read, first)
    return g and (g[0].get("valid_from"), g[0]["valid_to"])


def test_over_by_its_own_words():
    """The lines of the rows taken down by hand on 2026-12-22, and of the ones like them still served."""
    sun = date(2026, 12, 20)
    assert _over("free shot today only! new menus. weekly specials.", first=sun) == (None, "2026-12-20")
    assert _over("today only, perks members score a free regular fry", first=date(2026, 12, 15)) == (None, "2026-12-15")
    assert _over("20% off this week only!") == (None, "2026-11-29")                       # (that week's Sunday)
    assert _over("only this weekend --> 50% off on drink", first=date(2026, 12, 22)) == (None, "2026-12-27")
    assert _over("this friday only: half a dozen oysters $8", first=date(2026, 12, 22)) == (None, "2026-12-25")
    assert _over("every thursday till labor day weekend half off bottles", days=[3]) == (None, "2026-09-07")
    assert _over("sundays (memorial day weekend thru labor day) free sunday bbq", days=[6]) == (None, "2026-09-07")
    assert _over("$3.00 polish sausage 2nd monday in july 3pm - 5pm", days=[0]) == ("2027-07-12", "2027-07-12")
    assert _over("$18 byo flights on thursdays during the summer!", days=[3]) == (None, "2026-09-30")
    assert _over("kids eat free mondays this winter", days=[0]) == (None, "2027-03-31")
    assert _over("buy one pizza, get one 50% off expires 12/4/2026", days=[1]) == (None, "2026-12-04")
    # the same page read next June means that summer
    assert _over("half off wine every wednesday this summer", read=date(2027, 6, 10)) == (None, "2027-09-30")


def test_over_leaves_standing_offers_alone():
    for q in ("every monday half off bottles", "daily happy hour 4-6pm", "$5 drafts on the last tuesday of every month",
              "wings $1 sundays through the season", "happy hour today and every day 3-6pm", "summer rolls $6 all day",
              "closed labor day. half off wine every wednesday", "join us this week for $5 burgers every tuesday",
              "$8 burger at the dining room only", "nfl sundays through super bowl: $4 drafts"):
        assert _over(q, days=[1]) is None, q
    assert _over("$12 spritz through halloween", read=date(2026, 10, 5)) == (None, "2026-10-31")   # (still on: ends then)
    assert _over("today only, december 15, chicken tacos $10", days=[1]) is None             # (its weekly special stays)
    assert _over("free shot today only", valid_to="2026-12-31") is None                      # (a stated end is kept)
    # another item's line stored beside the offer's own
    assert _over(["$6 martini mondays: choose from the menu", "this week only: fireside nutcracker"],
                 title="$6 martinis on Mondays", days=[0]) is None


def test_over_date_words_must_be_the_weekly_offers_own():
    """(review of #422) lines made up by the reviewer: the date belongs to something else, or is a start or a clock time."""
    for q in ("half off burgers every tuesday. enjoy our patio this summer", "half off burgers every tuesday, new this fall!",
              "half off burgers every tuesday starting this winter", "half off burgers tuesday; brunch 1st sunday in january",
              "summer only patio seating. half off burgers tuesdays", "half off burgers every tuesday. gift card promo ends 12/1",
              "half off burgers every tuesday, closed until labor day", "half off burgers every tuesday until 9/10pm",
              "tuesday burgers half off. kitchen closed through christmas",
              "this tuesday only live music. half off burgers every tuesday",
              "best burger winner this summer - half off burgers every tuesday",
              "every tuesday half off burgers. new year's eve party till new year's day"):
        assert _over(q, title="Half off burgers", days=[1]) is None, q
    assert _over("happy hour mon-fri 4-6pm $5 drafts. this week only: free fries", title="$5 drafts happy hour",
                 days=[0, 1, 2, 3, 4]) is None
    # ... and the real lines that keep their end
    for t, d, q, end in (
            ("Half off all bottles of wine, Wed", 2, "make wednesdays your favorite day of the week. enjoy half off all bottles "
             "of wine every wednesday this summer , available all day.", "2026-09-30"),
            ("$18 BYO flights, Thu", 3, "$18 byo flights on thursdays during the summer!", "2026-09-30"),
            ("Mondays in-store: 20% off Levant shop grocery items", 0, "mondays in-store 20% off levant shop grocery*. stock "
             "up on your levant panty goodies on monday's this winter and save!", "2027-03-31")):
        assert _over(q, title=t, days=[d]) == (None, end), q


def test_over_only_from_a_line_the_page_still_prints():
    """(review of #422) a coupon whose old line said "expires 12/4" stands on the page as "expires 12/30" today."""
    con = fresh_db()
    row = dict(R("Topping Tuesday: second pizza 50% off", days=[1]), venue_id="node/7", deal_id="x", scope="venue")
    old, now = "topping tuesday second pizza 50% off expires 11/4/2031", "topping tuesday second pizza 50% off expires 12/30/2031"
    for page, want in ((now, None), (old, "2031-11-04")):
        got = dict(row)
        OT.fill(got, [old], page, SITE, "2031-11-28T10:00:00+00:00", con)
        assert got["valid_to"] == want, (page, got["valid_to"])
        ch = OT.changes_of(dict(row), [old], [page], [SITE], READ, kinds=("over",))
        assert [c["set"] for c in ch] == ([{"valid_to": want}] if want else [])


def test_over_counts_from_the_first_read_not_the_re_read():
    con = fresh_db()
    _seed(con, "d1", "Free shot", "free shot today only!", "free shot today only! new menus")
    r = dict(con.execute("SELECT * FROM deals WHERE deal_id='d1'").fetchone())
    con.execute("UPDATE deals SET first_seen='2031-11-20T10:00:00+00:00' WHERE deal_id='d1'")
    again = {**r, "deal_id": "d2", "title": "Free shot today", "valid_to": None}
    got = OT.fill(again, ["free shot today only!"], "free shot today only! new menus", SITE, "2031-11-28T10:00:00+00:00", con)
    assert again["valid_to"] == "2031-11-20" and got, (again["valid_to"], got)


# ------------------------------------------------------------------------------------------------ channel
def test_pickup_only_in_its_own_lines_or_a_heading_above():
    q = 'double pie deal $30 two 14" pies. pick up/carry out only.'
    assert OT.pickup_of(R("Two pies $30"), [q], None)
    q2 = "spend $40 or more and get $8 off. -for pick-up orders only. -good only 4pm - 8pm."
    assert OT.pickup_of(R("$8 off $40"), [q2], None)
    page = ("kettle pizza home menu specials pick up only pizza specials toppings: cheese | sausage | onion "
            + "x " * 300 + '16" large 1-topping pie, two salads and two sodas $21.99 call us')
    assert OT.pickup_of(R("Pie bundle $21.99"), ['16" large 1-topping pie, two salads and two sodas $21.99'], page)


def test_pickup_never_when_dine_in_or_delivery_is_named_or_negated():
    assert OT.pickup_of(R("Two pies $30"), ["two pies $30. dine-in, pick up or delivery."], None) is None
    assert OT.pickup_of(R("Two pies $30"), ["two pies $30. not valid for pick up orders only"], None) is None
    assert OT.pickup_of(R("Two pies $30"), ["two pies $30 dine-in or carry-out only"], None) is None
    # another section between the heading and the line: the heading is not this offer's
    page = "specials pick up only pizza specials cheese pie $9 " + "y " * 100 + "happy hour menu $5 wings 4-6pm"
    assert OT.pickup_of(R("$5 wings"), ["$5 wings 4-6pm"], page) is None


def test_online_coupon_of_an_ordering_page_and_code_at_checkout():
    url = "https://www.smorefood.com/order-online/kettle-houston-77000-abc"
    page = ("menu all day menu kettle 1 main st specials & coupons free free egg rolls (2) with purchase of $20 or "
            "more. $ 20.00 needed free free fried dumplings(8pcs) with purchase of $30 or more. $ 30.00 needed")
    q = "free fried dumplings(8pcs) with purchase of $30 or more. $ 30.00 needed"
    assert OT.online_of(R("Free dumplings with $30", channel="any"), [q], page, [url])
    assert OT.online_of(R("$5 off $35 with code SAVE5"), ["get $5 off any order over $35. use code: save5 at checkout. "
                                                          "order now"], None, [SITE])
    # a code shown at the register is not online
    assert OT.online_of(R("$5 off with code SAVE5"), ["show this code at checkout in store: save5. order now"], None,
                        [SITE]) is None
    # the same coupon wording on the venue's own page (not an ordering page): no checkout code, no change
    assert OT.online_of(R("Free dumplings with $30"), [q], page, [SITE]) is None


# ------------------------------------------------------------------------------------------------ dates
def test_holiday_named_by_the_row_gets_its_day_next_or_just_past():
    q = "open every day including father's day, with free kettle-branded golf balls for the first 50 dads."
    got = OT.holiday_of(R("Free golf balls for the first 50 dads on Father's Day"), [q], READ)
    assert got and got[0] == {"valid_from": "2032-06-20", "valid_to": "2032-06-20"}, got
    q2 = "dia de los muertos celebration join us for music, food & free tequila tastings."
    got = OT.holiday_of(R("Free tequila tastings at Dia de los Muertos celebration"), [q2], READ)
    assert got and got[0]["valid_to"] == "2031-11-02" and "already past" in got[1], got
    assert OT.holiday_of(R("$1 oysters on Thanksgiving"), ["$1 oysters thanksgiving day"], date(2031, 11, 20))[0][
        "valid_from"] == "2031-11-27"


def test_holiday_not_a_date_when_recurring_excluded_or_unquoted():
    assert OT.holiday_of(R("Taco Tuesdays (except Christmas)"), ["taco tuesdays except christmas"], READ) is None
    assert OT.holiday_of(R("$5 margaritas every day through Cinco de Mayo"), ["cinco de mayo"], READ) is None
    assert OT.holiday_of(R("Halloween costume party $5 shots"), ["$5 shots all night"], READ) is None   # not quoted
    assert OT.holiday_of(R("Closed on Christmas Day; $5 wings"), ["closed on christmas day"], READ) is None
    assert OT.holiday_of(R("Father's Day brunch", valid_from="2031-06-15"), ["father's day brunch"], READ) is None
    # a weekday row whose day the holiday is not on: no date
    assert OT.holiday_of(R("Mother's Day mimosas", days=[2]), ["mother's day mimosas $5"], READ) is None


# ------------------------------------------------------------------------------------------------ weekdays
CAL = ("kettle - all specials home menu specials saturday november 29th ~dog night~ $9 hot dog 06:00 pm - 10:00 pm "
       "sunday november 30th bottomless mimosas $25 11:00 am - 02:00 pm monday december 1st industry night $4 wells "
       "04:00 pm - 01:00 am tuesday december 2nd 1lb of wings $9 06:00 pm - 10:00 pm wednesday december 3rd trivia "
       "$5 pints 07:00 pm - 10:00 pm friday december 5th $5 domestic draft 11:00 am - 06:00 pm call directions")
# the same calendar showing three days only: a weekday missing from it says nothing
CAL3 = CAL.split(" wednesday december 3rd")[0].replace("saturday november 29th ~dog night~ $9 hot dog 06:00 pm - 10:00 pm ", "")


def test_calendar_days_from_a_week_calendar_on_a_sibling_page():
    got = OT.calendar_days_of(R("Bottomless mimosas $25"), ["bottomless mimosas $25"], [CAL])
    assert got and got[0] == [6], got
    assert OT.calendar_days_of(R("Bottomless mimosas $25", days=[6]), ["bottomless mimosas $25"], [CAL]) is None
    # a row that states its days (or names one in its title) keeps them: a partial match once narrowed stated days
    assert OT.calendar_days_of(R("Bottomless mimosas $25", days=[0, 5, 6]), ["bottomless mimosas $25"], [CAL]) is None
    assert OT.calendar_days_of(R("Bottomless mimosas $25 Mondays"), ["bottomless mimosas $25"], [CAL]) is None
    # only the head of the quote in the calendar ("happy hour ..." of another entry): no days
    assert OT.calendar_days_of(R("Industry night"), ["industry night $4 wells and $3 drafts"], [CAL]) is None
    assert OT.calendar_days_of(R("Bottomless mimosas $25"), ["bottomless mimosas $25"], [CAL3]) is None
    # not in the calendar, or no calendar
    assert OT.calendar_days_of(R("$7 burger"), ["smash burger $7 all day"], [CAL]) is None
    assert OT.calendar_days_of(R("Bottomless mimosas $25"), ["bottomless mimosas $25"], ["specials bottomless mimosas "
                                                                                        "$25 11:00 am"]) is None


def test_weekend_brunch_and_its_guards():
    page = ("bottomless brunch at kettle make your weekend feel brighter. join us for brunch. 90 minutes of "
            "bottomless mimosas with the purchase of any entree. reserve now")
    q = "90 minutes of bottomless mimosas with the purchase of any entree"
    assert OT.weekend_of(R("$30 bottomless brunch"), [q], page)[0] == [5, 6]
    assert OT.weekend_of(R("$30 bottomless brunch"), [q], page.replace("weekend", "daily")) is None
    assert OT.weekend_of(R("$30 bottomless brunch"), [q], "weekend brunch and friday " + page) is None
    assert OT.weekend_of(R("$30 bottomless brunch", days=[6]), [q], page) is None


def test_weekend_not_when_its_own_words_say_daily_or_a_weekday():
    page = "weekend brunch at kettle. $20 bottomless mimosas with entree, daily until 3pm"
    q = "$20 bottomless mimosas with entree, daily until 3pm"
    assert OT.weekend_of(R("$20 bottomless mimosas with entree, daily until 3pm"), [q], page) is None
    assert OT.weekend_of(R("Friday brunch $20 bottomless"), ["$20 bottomless mimosas"], "weekend brunch $20 bottomless "
                         "mimosas") is None


def test_dish_day():
    assert OT.dish_day_of(R("Buy one get one free Sunday roast, Saturdays 1-3pm", days=[5, 6]))[0] == [5]
    assert OT.dish_day_of(R("Sunday roast $18, Sundays", days=[6])) is None
    assert OT.dish_day_of(R("Sunday brunch $18", days=[5, 6])) is None


# ------------------------------------------------------------------------------------------------ write point + job
def _seed(con, did, title, quote, page, url=SITE, days=None, channel="in_store", at="2031-11-28T10:00:00+00:00"):
    con.execute("INSERT INTO deals (deal_id, scope, venue_id, title, summary, items, deal_type, days, channel, trust, "
                "status, first_seen, last_checked, found_by) VALUES (?, 'venue', 'node/7', ?, ?, '[]', 'special', ?, ?, "
                "'confirmed', 'active', ?, ?, ?)", (did, title, title, json.dumps(days) if days else None, channel, at,
                                                    at, "pageset:" + url))
    con.execute("INSERT INTO evidence (deal_id, url, host, kind, quote, page_confirmed, checked_at) VALUES "
                "(?, ?, 'kettle.test', 'venue_site', ?, 1, ?)", (did, url, quote, at))
    con.execute("INSERT OR REPLACE INTO page_snapshot (hash, text, chars, url, at) VALUES (?, ?, ?, ?, ?)",
                (did + "h", page, len(page), url, at))


def test_job_dry_run_apply_and_undo():
    con = fresh_db()
    _seed(con, "d1", "Two pies $30, pick up or carry out only", 'two pies $30. pick up/carry out only.',
          'specials two pies $30. pick up/carry out only. menu')
    _seed(con, "d2", "Free golf balls for the first 50 dads on Father's Day",
          "open every day including father's day, with free golf balls for the first 50 dads.",
          "faq is kettle open on father's day? yes - open every day including father's day, with free golf balls for "
          "the first 50 dads.", url=SITE + "story")
    _seed(con, "d3", "Bottomless mimosas $25", "bottomless mimosas $25", "home specials bottomless mimosas $25 "
          "11:00 am - 02:00 pm all specials", url=SITE + "home")
    con.execute("INSERT INTO page_snapshot (hash, text, chars, url, at) VALUES ('calh', ?, ?, ?, ?)",
                (CAL, len(CAL), SITE + "all-specials", "2031-11-28T10:00:00+00:00"))
    _seed(con, "d4", "$7 burger", "smash burger $7", "menu smash burger $7 fries", url=SITE + "menu")
    con.commit()
    p = OT.plan(con)
    by = {o["deal_id"]: o for o in p["rows"]}
    assert set(by) == {"d1", "d2", "d3"}, by
    assert by["d1"]["changes"][0]["set"] == {"channel": "pickup"}
    assert by["d2"]["changes"][0]["set"]["valid_from"] == "2032-06-20"
    assert by["d3"]["changes"][0]["set"] == {"days": [6]}
    assert con.execute("SELECT channel FROM deals WHERE deal_id='d1'").fetchone()[0] == "in_store"   # dry run
    log = str(TMP / f"ot{_n[0]}.jsonl")
    done = OT.apply(con, p, log)
    assert done["rows"] == 3, done
    assert con.execute("SELECT channel FROM deals WHERE deal_id='d1'").fetchone()[0] == "pickup"
    assert {r[0] for r in con.execute("SELECT value FROM tags WHERE deal_id='d1' AND dim='gate'")} == {"pickup_only"}
    assert json.loads(con.execute("SELECT days FROM deals WHERE deal_id='d3'").fetchone()[0]) == [6]
    assert con.execute("SELECT COUNT(*) FROM deal_change WHERE source=?", (OT.SOURCE,)).fetchone()[0] == 3
    assert OT.plan(con)["rows"] == []                                   # idempotent
    try:
        OT.apply(con, p, log)
        raise AssertionError("an existing log must not be reused")
    except FileExistsError:
        pass
    # a row changed since by another writer is left alone by the undo
    con.execute("UPDATE deals SET channel='any' WHERE deal_id='d1'")
    con.commit()
    u = OT.undo(con, log)
    assert u == {"changed_since": 1, "undone": 2}, u
    assert con.execute("SELECT valid_from FROM deals WHERE deal_id='d2'").fetchone()[0] is None
    assert con.execute("SELECT days FROM deals WHERE deal_id='d3'").fetchone()[0] is None
    assert con.execute("SELECT channel FROM deals WHERE deal_id='d1'").fetchone()[0] == "any"


def test_owner_decided_and_parser_rows_are_skipped():
    con = fresh_db()
    _seed(con, "d1", "Two pies $30, pick up or carry out only", 'two pies $30. pick up/carry out only.',
          'specials two pies $30. pick up/carry out only. menu')
    con.execute("UPDATE deals SET found_by='rolling:kettle.test/' WHERE deal_id='d1'")
    con.commit()
    p = OT.plan(con)
    assert p["rows"] == [] and p["skipped"] == {"parser_row": 1}, p


def _write(con, title, quote, page, url=SITE, days=None):
    row = {"scope": "venue", "venue_id": "node/7", "title": title, "summary": title,
           "items": [{"name": "pies", "price": 30.0}], "deal_type": "bundle", "days": days, "start_time": None,
           "end_time": None, "trust": "confirmed", "status": "active", "channel": "in_store"}
    ev = [{"url": url, "host": "kettle.test", "kind": "venue_site", "quote": quote, "page_confirmed": 1,
           "checked_at": "2031-11-28T10:00:00+00:00"}]
    tags: dict = {}
    did = writer.write_local(con, row, tags, ev, source="pageset:" + url, page_text=page, page_url=url,
                             fetched_at="2031-11-28T10:00:00+00:00")
    con.commit()
    return did


def test_write_point_sets_pickup_and_date_and_switch_off_is_main():
    con = fresh_db()
    did = _write(con, "Two pies $30", "two pies $30. pick up/carry out only.", "specials two pies $30. pick up/carry "
                 "out only. menu")
    assert con.execute("SELECT channel FROM deals WHERE deal_id=?", (did,)).fetchone()[0] == "pickup"
    assert "pickup_only" in {r[0] for r in con.execute("SELECT value FROM tags WHERE deal_id=? AND dim='gate'", (did,))}
    did2 = _write(con, "Free tequila tastings at Dia de los Muertos celebration",
                  "dia de los muertos celebration join us for music & free tequila tastings.",
                  "promotions dia de los muertos celebration join us for music & free tequila tastings. taco tuesdays")
    assert con.execute("SELECT valid_to FROM deals WHERE deal_id=?", (did2,)).fetchone()[0] == "2031-11-02"
    for off in ("0",):                  # (2026-12-08) unset is on now: 0 is the off path
        os.environ["ATLAS_OFFER_TERMS"] = off
        try:
            con = fresh_db()
            did = _write(con, "Two pies $30", "two pies $30. pick up/carry out only.", "specials two pies $30. pick "
                         "up/carry out only. menu")
            assert con.execute("SELECT channel FROM deals WHERE deal_id=?", (did,)).fetchone()[0] == "in_store"
        finally:
            os.environ["ATLAS_OFFER_TERMS"] = "1"


# ------------------------------------------------------------------------------------------------ review of terms2
def test_review_calendar_year_wrap_and_sparse_event_lists():
    wrap = ("specials thursday december 31st nye party $5 champagne 08:00 pm - 01:00 am friday january 1st brunch "
            "$10 mimosas 11:00 am - 02:00 pm saturday january 2nd $5 drafts 11:00 am - 06:00 pm")
    assert OT.calendar_days_of(R("NYE party $5 champagne"), ["nye party $5 champagne"], [wrap]) is None
    sparse = ("events thursday november 26th thanksgiving $15 take & bake lasagna meal 11:00 am - 08:00 pm monday "
              "december 1st trivia $5 pints 07:00 pm - 09:00 pm thursday december 25th closed saturday february 14th "
              "valentine's prix fixe $60 05:00 pm - 10:00 pm")
    assert OT.calendar_days_of(R("$15 take & bake lasagna meal"), ["$15 take & bake lasagna meal"], [sparse]) is None


def test_review_holiday_false_positives():
    assert OT.holiday_of(R("Eastern Shore oysters $1"), ["$1 eastern shore oysters"], READ) is None
    assert OT.holiday_of(R("Christmas cocktail pop-up"), ["christmas cocktail pop-up bar open nightly"], READ) is None
    assert OT.holiday_of(R("Christmastime cocktails $12"), ["christmastime cocktails $12"], READ) is None
    assert OT.holiday_of(R("Cinco de Mayo Restaurant taco tuesday"), ["cinco de mayo restaurant taco tuesday $2"],
                         READ) is None
    got = OT.holiday_of(R("Free pie on Christmas Day"), ["free slice of pie with dinner on christmas day"], READ)
    assert got and got[0]["valid_from"] == "2031-12-25", got


def test_review_pickup_wording():
    assert OT.pickup_of(R("Free wings"), ["free wings, pick up only one free order per visit"], None) is None
    assert OT.pickup_of(R("Family meal $40"), ["family meal $40. takeout only, not valid for dine-in"], None)


def test_review_write_point_keeps_days_the_job_set_from_a_sibling_calendar():
    con = fresh_db()
    _seed(con, "d3", "Bottomless mimosas $25", "bottomless mimosas $25", "home specials bottomless mimosas $25 "
          "11:00 am - 02:00 pm all specials", url=SITE + "home")
    con.execute("INSERT INTO page_snapshot (hash, text, chars, url, at) VALUES ('calh', ?, ?, ?, ?)",
                (CAL, len(CAL), SITE + "all-specials", "2031-11-28T10:00:00+00:00"))
    con.commit()
    OT.apply(con, OT.plan(con), str(TMP / f"keep{_n[0]}.jsonl"))
    assert json.loads(con.execute("SELECT days FROM deals WHERE deal_id='d3'").fetchone()[0]) == [6]
    # the next read of the home page (no calendar in hand) states no days: the job's Sunday is kept
    row = {"deal_id": "d3", "scope": "venue", "venue_id": "node/7", "title": "Bottomless mimosas $25",
           "summary": "Bottomless mimosas $25", "items": [], "deal_type": "special", "days": None, "start_time": None,
           "end_time": None, "trust": "confirmed", "status": "active", "channel": "in_store"}
    ev = [{"url": SITE + "home", "host": "kettle.test", "kind": "venue_site", "quote": "bottomless mimosas $25",
           "page_confirmed": 1, "checked_at": "2031-11-29T10:00:00+00:00"}]
    writer.write_local(con, row, {}, ev, source="pageset:" + SITE, page_text="home specials bottomless mimosas $25 "
                       "11:00 am - 02:00 pm all specials", page_url=SITE + "home", fetched_at="2031-11-29T10:00:00+00:00")
    con.commit()
    assert json.loads(con.execute("SELECT days FROM deals WHERE deal_id='d3'").fetchone()[0]) == [6]


if __name__ == "__main__":
    fns = [v for k, v in globals().items() if k.startswith("test_") and callable(v)]
    ok = 0
    for fn in fns:
        try:
            fn()
            print("PASS", fn.__name__)
            ok += 1
        except Exception:
            import traceback
            traceback.print_exc()
            print("FAIL", fn.__name__)
    print(f"{ok}/{len(fns)} passed")
    sys.exit(0 if ok == len(fns) else 1)
