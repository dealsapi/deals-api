"""Offline tests for "Row terms the page states" (2026-11-30; atlas/row_terms.py, the today-block rule in
atlas/rolling.py, discover.apply_closure, page_set's channel / code, writer.write_local's checks, doubt.py's
terms_doubt, `jobs hold-row-terms`; docs/DECISIONS.md 2026-11-30).

Fixture pages are invented (venues, offers, prices and codes made up); every date is fixed (2031) or relative to a
fixed one passed in, so no test depends on the day it runs. No network (sockets refused), no LLM (the entry reader is
faked). Own temporary DB.

    .venv/bin/python tests/atlas/test_row_terms.py
"""
import _nomodel  # noqa: F401  (review of #81) first: no test reaches a model (tests/atlas/_nomodel.py)
import json
import os
import sys
import tempfile
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TMP = Path(tempfile.mkdtemp(prefix="atlas_rowterms_"))
os.environ["DEALFINDER_ATLAS_DB"] = str(TMP / "atlas0.db")
os.environ["ATLAS_REST_FILE"] = str(TMP / "rests.json")
os.environ["ATLAS_OSM_EXTRACT"] = "0"
os.environ.pop("DEALFINDER_PUBLIC", None)
os.environ.pop("ATLAS_ROLLING_PARSER", None)
os.environ.pop("ATLAS_HOLD_TERMS", None)
os.environ["ATLAS_ROW_CHECK"] = "0"   # (2026-12-10) the row check is on by default; its own tests are test_row_check.py
sys.path.insert(0, str(ROOT))

import socket  # noqa: E402


def _no_socket(*a, **k):
    raise OSError("no network in tests")


socket.create_connection = _no_socket

from dealfinder import livefetch as lf  # noqa: E402
from dealfinder.atlas import discover, doubt, rolling, row_terms as RT, store, writer  # noqa: E402
from dealfinder.atlas import holds  # noqa: E402  (plan PR 21: holds live in the hold table)
from dealfinder.atlas import venues as _venues  # noqa: E402

_venues._nominatim = _no_socket

FRI = date(2031, 3, 7)            # a Friday
MON = FRI + timedelta(days=3)
HOME = "https://kettle.test/"
_n = [0]
CALLS: list = []


def fake_classify(venue, entries):
    CALLS.append([t for _k, t in entries])
    out = {}
    for k, t in entries:
        price = float(t.split("$")[1].split()[0]) if "$" in t else None
        out[k] = {"kind": "offer", "deal_type": "price_point", "items": [{"name": t[:40], "price": price,
                                                                          "regular_price": None}],
                  "categories": ["drinks"], "label": None}
    return out, {"cost_usd": 0.0}


def fresh_db():
    _n[0] += 1
    store.DB = TMP / f"atlas{_n[0]}.db"
    lf.CACHE.clear()
    con = store.connect()
    con.execute("INSERT INTO venues (venue_id, name, norm_name, amenity, lat, lon, cell, website, addr, source) VALUES "
                "('node/7', 'The Copper Kettle', 'copper kettle', 'bar', 40.7845, -73.9775, ?, 'https://kettle.test/',"
                " '100 Main St', 'osm')", (store.cell_of(40.7845, -73.9775),))
    con.commit()
    CALLS.clear()
    return con


def home_page(entries: list[str]) -> str:
    return ("the copper kettle home about us specials " + " ".join(entries) + " all specials our story location "
            "100 main st get directions")


# ------------------------------------------------------------------------------------------------ 1. today block
def test_a_today_block_entry_with_no_weekday_gets_no_row_and_no_reading():
    con = fresh_db()
    hh = "happy hour | $7 wells 04:00 pm - 07:00 pm"
    for d in (FRI, MON):
        text = home_page([hh])
        work = rolling.read_page(con, HOME, text, d, "node/7", home=True)
        assert work and work["fits"] and work["kind"] == "today", work and work.get("misfits")
        res = rolling.write_page(con, work, page_raw=f"<p>{text}</p>", classify_fn=fake_classify, now=f"{d}T15:00:00+00:00")
        con.commit()
        assert res["undated"] == 1 and res["rows"] == 0 and res["stored"] == 0, res
    assert CALLS == [], "an entry that can never get a row is never sent to the model"
    assert con.execute("SELECT COUNT(*) FROM deals WHERE found_by LIKE 'rolling:%'").fetchone()[0] == 0
    # the state still records the mornings it was read (history), but no row carries them
    st = [json.loads(r[0]) for r in con.execute("SELECT state FROM rolling_entry")]
    assert st and sorted(st[0]["days"]) == ["0", "4"], st


def test_a_today_block_entry_that_states_its_days_gets_those_days():
    con = fresh_db()
    taco = "taco tuesday $2 tacos 04:00 pm - 09:00 pm"
    daily = "daily happy hour $5 drafts 03:00 pm - 06:00 pm"
    text = home_page([taco, daily])
    work = rolling.read_page(con, HOME, text, FRI, "node/7", home=True)
    res = rolling.write_page(con, work, page_raw=f"<p>{text}</p>", classify_fn=fake_classify,
                             now=f"{FRI}T15:00:00+00:00")
    con.commit()
    assert res["undated"] == 0 and res["stored"] == 2, res
    got = {r[0]: (r[1], r[2]) for r in con.execute("SELECT title, days, start_time FROM deals WHERE status='active'")}
    taco_row = next(v for k, v in got.items() if "taco" in k.lower())
    assert taco_row == ("[1]", "16:00"), got          # Tuesday (its words), not Friday (the morning it was read)
    hh_row = next(v for k, v in got.items() if "drafts" in k.lower())
    assert hh_row[0] is None, got                      # "daily": every day, stored as no days


def test_a_stored_today_block_row_is_held_not_retired():
    con = fresh_db()
    hh = "happy hour | $7 wells 04:00 pm - 07:00 pm"
    text = home_page([hh])
    work = rolling.read_page(con, HOME, text, FRI, "node/7", home=True)
    # the row the parser wrote before this change: "Fri", from the morning it was read
    k = next(iter(work["state"]))
    did = "rtodayrow000001"
    con.execute("INSERT INTO deals (deal_id, scope, venue_id, title, items, deal_type, days, start_time, end_time, trust, "
                "status, first_seen, last_checked, found_by) VALUES (?, 'venue', 'node/7', 'Happy hour | $7 wells, Fri "
                "4-7pm', '[]', 'happy_hour', '[4]', '16:00', '19:00', 'stated', 'active', '2031-03-07', '2031-03-07', "
                "'rolling:kettle.test')", (did,))
    con.execute("INSERT INTO evidence (deal_id, url, host, kind, quote, page_confirmed, checked_at) VALUES "
                "(?, ?, 'kettle.test', 'venue_site', 'happy hour | $7 wells', 1, '2031-03-07')", (did, HOME))
    con.execute("INSERT INTO deal_refresh (deal_id, url, linked_at) VALUES (?, ?, '2031-03-07')", (did, HOME))
    rolling.save_state(con, work["canon"], work["site"], work["state"], {k: [did]}, "2031-03-07T15:00:00+00:00")
    con.commit()
    work = rolling.read_page(con, HOME, home_page([hh]), MON, "node/7", home=True)
    res = rolling.write_page(con, work, page_raw="<p>x</p>", classify_fn=fake_classify, now=f"{MON}T15:00:00+00:00")
    con.commit()
    assert res["held_undated"] == 1 and res["retired_own"] == 0 and res["stored"] == 0, res
    r = con.execute("SELECT status, days FROM deals WHERE deal_id=?", (did,)).fetchone()
    assert tuple(r) == ("active", "[4]"), tuple(r)     # not retired, not rewritten to "Mon & Fri"
    assert doubt.doubts(con, [did]) == {did: "terms_doubt"}
    assert RT.today_box_ids(con).keys() == {did}
    # the owner's restore after the hold wins (doubt.py)
    con.execute("INSERT INTO deal_override (at, deal_id, venue_id, status, reason, by) VALUES "
                "('2099-01-01T00:00:00+00:00', ?, 'node/7', 'restore', 'checked', 'owner')", (did,))
    assert doubt.doubts(con, [did]) == {}


def test_printed_items_keep_only_regular_prices_the_entry_prints():
    items = [{"name": "misguided marg", "price": 8.0, "regular_price": 9.0},
             {"name": "well drinks", "price": 6.0, "regular_price": 7.0}]
    out = rolling.printed_items(items, "happy hour! $ 8 misguided marg $6 well drinks reg. $7")
    assert [i["regular_price"] for i in out] == [None, 7.0], out
    assert items[0]["regular_price"] == 9.0, "the reading itself is not changed"


# ------------------------------------------------------------------------------------------------ 2. start date
def test_a_closure_not_yet_begun_moves_no_start_date():
    con = fresh_db()
    con.execute("INSERT INTO deals (deal_id, scope, venue_id, title, items, deal_type, days, trust, status, first_seen) "
                "VALUES ('d1', 'venue', 'node/7', 'Rib plate $17, Fri', '[]', 'special', '[4]', 'stated', 'active', "
                "'2031-03-01')")
    con.execute("INSERT INTO meta VALUES (?, ?)", (discover.CLOSURE_META + "node/7", json.dumps(
        {"from": "2031-12-25", "to": "2031-12-26", "quote": "closed december 25-26", "url": HOME})))
    assert discover.apply_closure(con, "node/7", "2031-03-07") == 0
    assert con.execute("SELECT valid_from FROM deals WHERE deal_id='d1'").fetchone()[0] is None
    # in force: held until the day after (the venue's own notice)
    assert discover.apply_closure(con, "node/7", "2031-12-25") == 1
    assert con.execute("SELECT valid_from FROM deals WHERE deal_id='d1'").fetchone()[0] == "2031-12-27"


def test_a_closure_is_kept_once_it_is_over():
    con = fresh_db()
    for c, today in ((("2031-12-01", "2031-12-31"), "2031-12-01"), (("2031-12-02", "2032-01-01"), "2031-12-02"),   # read again
                     (("2032-02-01", "2032-02-10"), "2032-01-20")):                                              # another one
        discover.store_closure(con, "node/7", (*c, "closed", HOME), today)
    discover.apply_closure(con, "node/7", "2032-02-10")
    discover.apply_closure(con, "node/7", "2032-02-11")
    discover.apply_closure(con, "node/7", "2032-02-12")
    got = [[json.loads(x)["to"] if x else None for x in r] for r in con.execute(
        "SELECT before, after FROM place_change WHERE place_id='node/7' AND field='closure' ORDER BY change_id")]
    assert got == [[None, "2031-12-31"], ["2032-01-01", "2032-02-10"], ["2032-02-10", None]], got


def test_start_unquoted():
    page = "specials every friday, rib plate special: $17. dine-in or pickup. new year's eve dinner $60 per guest"
    assert RT.start_unquoted({"valid_from": "2031-12-27"}, ["every friday, rib plate special: $17"], page, "2031-03-07")
    assert RT.start_unquoted({"valid_from": "2031-12-31"}, ["new year's eve dinner $60 per guest"], page,
                             "2031-03-07") is None
    assert RT.start_unquoted({"valid_from": "2031-03-01"}, ["every friday"], page, "2031-03-07") is None   # past


# ------------------------------------------------------------------------------------------------ 3. days
def _row(days=None, vf=None, vt=None):
    return {"days": days, "valid_from": vf, "valid_to": vt}


def test_days_adjacent_to_the_quote():
    # (2026-11-30, two-reader read) kept: `days_quote` (its quote names one run of days with a clock; the row is every
    # day) and `days_dated` (the page dates the offer)
    q = "happy hour: 3 pm to 6 pm monday thru friday $2 off wine and beer"
    got = RT.days_check(_row(None), q, "menu " + q + " desserts")
    assert got and got[0] == "days_quote", got
    assert RT.days_conflict(_row([0, 1, 2, 3, 4]), q, "menu " + q) is None
    lst = "specials monday november 30th happy hour! $10 margaritas | $8 drafts 04:00 pm - 07:00 pm tuesday december 1st"
    got = RT.days_check(_row(None), "happy hour! $10 margaritas | $8 drafts", lst)
    assert got and got[0] == "days_dated", got
    assert RT.days_conflict(_row(None), "happy hour! $10 margaritas | $8 drafts", lst, rules=("days_quote",)) is None
    # removed: an undated weekday heading above the quote, a schedule block beside the offer
    kids = ("today's daily specials kids eat free every monday! 1 free kids meal with $20 order 2 free kids meals with "
            "$40 order 3 free kids meals with $60 order. limit 3.")
    assert RT.days_conflict(_row(None), "1 free kids meal with $20 order", kids) is None
    after = ("social hour drinks $3 off specialty cocktails, $6 house wine & $1 off draft beers tuesday social hour 3 pm "
             "- 6 pm wednesday social hour 3 pm - 6 pm thursday social hour 3 pm - 6 pm friday social hour 3 pm - 6 pm "
             "saturday social hour 3 pm - 6 pm")
    assert RT.days_conflict(_row([1]), "$3 off specialty cocktails, $6 house wine & $1 off draft beers", after) is None
    menu = ("happy hour monday - friday: 4 pm -10pm saturday: 3:30 pm - 6:30 pm sunday: 5 pm - 8 pm happy hour menu "
            "cheeseburger $ 10 wings $ 12 happy hour wines house chardonnay $ 5 house cabernet $ 5 bar menu")
    assert RT.days_conflict(_row([6]), "house chardonnay $ 5", menu) is None
    # guards: a loyalty / member perk has no schedule of its own; a row another of whose quotes says daily
    perk = "join rancho rewards! monday-thursday 4pm-7pm earn 1 point for every $2 spent, unlock $5 off"
    assert RT.days_conflict({**_row(None), "title": "$5 off with rewards"}, perk, "bar menu " + perk) is None
    assert RT.days_conflict(_row(None), "happy hour! $10 margaritas | $8 drafts", lst,
                            quotes=["join us daily for happy hour! $7 cans 04:00 pm - 07:00 pm"]) is None
    dates = ("december movie lineup * december 4th - film one * december 11th - film two * december 18th - film three "
             "* wednesday, december 23rd - film four $29.99 movie night experience 1 entree 1 cocktail")
    T = "2031-11-30"
    assert RT.days_conflict(_row([2, 4], "2031-12-04", "2031-12-23"), "$29.99 movie night experience", dates, T)
    assert RT.days_conflict(_row([2, 4], "2031-12-04", "2031-12-23"), "$29.99 movie night experience",
                            dates.replace("december 4th", "december 4th - december 23rd"), T) is None, "a from-to range"
    assert RT.days_conflict(_row(None, "2031-12-23", "2031-12-23"), "$29.99 movie night experience", dates, T) is None
    event = ("holiday tasting dec 12 2:00 pm - 5:00 pm sip 5 sparkling wines with cookies. tickets are $35, and bring a "
             "new toy to take $10 off. read more")
    assert RT.days_conflict(_row(None), "tickets are $35, and bring a new toy to take $10 off", event, T)
    assert RT.days_conflict(_row(None), "tickets are $35, and bring a new toy to take $10 off", event,
                            "2031-12-13") is None, "a date already past is not judged"


def test_days_checks_that_do_not_hold():
    # opening hours are not the offer's schedule
    hours = "hours mon-thu 11am-10pm fri-sat 11am-11pm $5 burgers all day"
    assert RT.days_conflict(_row(None), "$5 burgers all day", hours) is None
    # a day-by-day list prints the entry under several days: one agreeing place is enough
    lst = ("monday november 30th $10 martini specials 04:00 pm - 10:00 pm wednesday december 2nd $10 martini specials "
           "04:00 pm - 10:00 pm")
    assert RT.days_conflict(_row([0, 2]), "$10 martini specials", lst) is None
    assert RT.days_conflict(_row([2]), "$10 martini specials", lst) is None
    # a day named in passing inside a long quote does not hold an every-day... unless it is the quote's one day run
    q = "$5 mai tais every day, they'll make your monday and your friday better"
    assert RT.days_conflict(_row(None), q, "tiki bar " + q) is None             # "every day" in the quote
    # a weekday heading after a block: the quote is under that day
    p = "happy hour monday-friday 3pm-6pm $5 wells tuesday taco specials all day margaritas $7"
    assert RT.days_conflict(_row([1]), "margaritas $7", p) is None
    # the next day's heading printed right after an entry is not the entry's day
    p = "specials wednesday: $1 wings | thursday: $10 burgers friday: $5 fireball shots"
    assert RT.days_conflict(_row([3]), "$10 burgers", p) is None
    # the tail of the line before ("$10 burgers every thursday and [game day promos]") is not a heading
    p = "from $1 wings every wednesday, $10 burgers every thursday and game day promos like $3 beers"
    assert RT.days_conflict(_row(None), "game day promos like $3 beers", p) is None
    # a weekday with its own clock window is a schedule line (opening hours), not the heading of what follows
    p = "tasting room hours friday: 2pm-8pm saturday: 12pm-8pm sunday: 12pm-6pm ** complimentary delivery available **"
    assert RT.days_conflict(_row(None), "complimentary delivery available", p) is None
    # a date that is another coupon's expiry, or already past, is not the offer's date
    p = "use coupon code: game15 expires: december 9, 2031 free appetizer (limited time) on orders over $25"
    assert RT.days_conflict(_row(None), "free appetizer (limited time) on orders over $25", p, "2031-12-01") is None
    p = "thanksgiving reservations thursday, november 27 | 5 pm - 11 pm happy hour 4pm - 7pm draft beer 10"
    assert RT.days_conflict(_row(None), "happy hour 4pm - 7pm draft beer 10", p, "2031-12-01") is None
    # "daily specials" is a heading, not a schedule
    assert RT.days_conflict(_row([4]), "$6 fish tacos", "daily specials friday $6 fish tacos") is None
    # nothing adjacent: no judgement
    assert RT.days_conflict(_row([3]), "$6 fish tacos", "our menu $6 fish tacos and more") is None


# ------------------------------------------------------------------------------------------------ 4. channel / code
def test_channel_and_code_the_page_states():
    slice_page = ("order online 15% off online orders popular items monday-thursday specials two large pizzas special "
                  "original price was $ 30.00 discounted price is $25.50 friday special")
    got = RT.channel_code(["original price was $ 30.00"], slice_page)
    assert got["channel"] == "online", got
    shop = "cleanses choose options choose options 1-day reset cleanse bonus: free cooler bag $72.00 reg."
    assert RT.channel_code(["bonus: free cooler bag"], shop)["channel"] == "online"
    banner = "cart close cyber monday! 25% off everything with code monday25 close order now our flavors"
    got = RT.channel_code(["cyber monday! 25% off everything with code monday25"], banner)
    assert got == {"channel": None, "code": "MONDAY25", "why": None}, got
    assert RT.code_of("use code SAVEBIG at checkout") == "SAVEBIG"
    assert RT.code_of("use code below at checkout") is None and RT.code_of("dress code: casual") is None
    assert RT.channel_code(["$5 burgers"], "happy hour $5 burgers dine-in only")["channel"] is None
    assert RT.channel_conflict({"channel": "in_store", "code": None}, ["bonus: free cooler bag"], shop)
    assert RT.channel_conflict({"channel": "online", "code": None}, ["bonus: free cooler bag"], shop) is None
    assert RT.channel_conflict({"channel": "any", "code": "MONDAY25"},
                               ["cyber monday! 25% off everything with code monday25"], banner) is None


# ------------------------------------------------------------------------------------------------ the write point
def _write(con, did, days, *, fixed=False, extractor=None, basis=(), quote, page, title="Kids meal deal"):
    row = {"deal_id": did, "scope": "venue", "venue_id": "node/7", "title": title, "summary": title,
           "items": [{"name": "kids meal", "price": 0.0}], "deal_type": "free_item", "days": days, "start_time": None,
           "end_time": None, "trust": "stated" if "stated" in store.TRUST else "reported", "status": "active",
           "channel": "in_store"}
    if fixed:
        row["_fixed"] = True
    tags = {"basis": list(basis)} if basis else {}
    ev = [{"url": HOME, "host": "kettle.test", "kind": "venue_site", "quote": quote, "page_confirmed": 1,
           "checked_at": "2031-03-07T10:00:00+00:00"}]
    writer.write_local(con, row, tags, ev, source="pageset:" + HOME, page_text=page, page_url=HOME,
                       fetched_at="2031-03-07T10:00:00+00:00", extractor=extractor)
    con.commit()
    return row


def test_a_new_row_whose_days_disagree_with_the_page_is_held_and_a_rewrite_lifts_it():
    con = fresh_db()
    q = "kids eat free mon-thur 4pm - 8pm, 1 free kids meal with $20 order"
    page = "specials " + q + ". limit 3."
    _write(con, "k1", None, fixed=True, extractor="pageset:abc:sonnet", basis=["days_unstated"], quote=q, page=page)
    assert doubt.doubts(con, ["k1"]) == {"k1": "terms_doubt"}
    m = json.loads(holds.row_key(con, 'hold_terms:k1')[0])
    assert m["cause"] == "days_quote" and "[0, 1, 2, 3]" in m["why"], m
    # the next read writes it with Mon-Thu (other terms): the hold is lifted by itself and the writer finds it stated
    _write(con, "k1", [0, 1, 2, 3], fixed=True, extractor="pageset:abc:sonnet", quote=q, page=page)
    assert doubt.doubts(con, ["k1"]) == {}
    assert holds.row_key(con, 'hold_terms:k1') is None
    # off: nothing held at read time
    os.environ["ATLAS_HOLD_TERMS"] = "0"
    try:
        assert RT.holds(con, ["k1"]) == {}
    finally:
        os.environ.pop("ATLAS_HOLD_TERMS", None)


def test_a_page_set_rewrite_that_loses_a_stated_weekday_is_held():
    con = fresh_db()
    page = "today's specials: monday 5 free wings. get 5 free wings with the purchase of 10 wings. dine in only."
    _write(con, "w1", [0], quote="monday 5 free wings", page=page, title="5 free wings, Mon")
    before = con.execute("SELECT days FROM deals WHERE deal_id='w1'").fetchone()[0]
    _write(con, "w1", None, fixed=True, extractor="pageset:abc:sonnet", basis=["days_unstated"],
           quote="get 5 free wings with the purchase of 10 wings", page=page, title="5 free wings")
    assert con.execute("SELECT days FROM deals WHERE deal_id='w1'").fetchone()[0] == before == "[0]"
    held = con.execute("SELECT reason FROM deal_change WHERE old_deal_id='w1' AND status='held'").fetchone()
    assert held and "days_erased" in held[0], held
    assert doubt.doubts(con, ["w1"]) == {"w1": "rewrite_unlocated"}
    # a page-set row whose page states every day (no days_unstated basis) is a real move to daily, not an erasure
    con.execute("DELETE FROM deal_change WHERE old_deal_id='w1'")
    _write(con, "w1", None, fixed=True, extractor="pageset:abc:sonnet", quote="5 free wings every day",
           page="5 free wings every day", title="5 free wings")
    assert con.execute("SELECT days FROM deals WHERE deal_id='w1'").fetchone()[0] is None
    # the rolling parser's rows are never held so (their days are the list's structure)
    con.execute("UPDATE deals SET days='[0]' WHERE deal_id='w1'")
    con.execute("DELETE FROM deal_change WHERE old_deal_id='w1'")
    _write(con, "w1", None, fixed=True, extractor="rolling:v1", basis=["days_unstated"], quote="5 free wings",
           page=page, title="5 free wings")
    assert not con.execute("SELECT 1 FROM deal_change WHERE old_deal_id='w1' AND status='held'").fetchone()


# ------------------------------------------------------------------------------------------------ the job
def test_hold_row_terms_job_dry_run_then_apply():
    con = fresh_db()
    con.execute("INSERT INTO deals (deal_id, scope, venue_id, title, items, deal_type, days, valid_from, trust, status, "
                "first_seen) VALUES ('c1', 'venue', 'node/7', 'Rib plate $17, Fri', '[]', 'special', '[4]', "
                "'2031-12-27', 'stated', 'active', '2031-03-01')")
    con.execute("INSERT INTO deals (deal_id, scope, venue_id, title, items, deal_type, days, valid_from, trust, status, "
                "first_seen) VALUES ('c2', 'venue', 'node/7', 'Reuben $18, Thu', '[]', 'special', '[3]', "
                "'2031-12-27', 'stated', 'active', '2031-03-01')")
    con.execute("INSERT INTO deal_override (at, deal_id, venue_id, status, reason, by) VALUES "
                "('2031-03-02', 'c2', 'node/7', 'restore', 'checked', 'owner')")
    con.execute("INSERT INTO meta VALUES (?, ?)", (discover.CLOSURE_META + "node/7", json.dumps(
        {"from": "2031-12-25", "to": "2031-12-26", "quote": "closed december 25-26", "url": HOME})))
    con.commit()
    # (2026-11-30, two-reader read) a closure-made start date is repaired, not held
    assert RT.hold_job(con, apply=False, served_only=False, today="2031-03-07")["counts"]["start_date"] == 0
    dry = RT.repair_job(con, apply=False, served_only=False, today="2031-03-07")
    assert dry["counts"]["start_date"] == 2 and dry["owner_decision"] == 1 and not dry["applied"], dry["counts"]
    assert con.execute("SELECT valid_from FROM deals WHERE deal_id='c1'").fetchone()[0] == "2031-12-27", "a dry run"
    ap = RT.repair_job(con, apply=True, served_only=False, today="2031-03-07")
    assert ap["applied"] == {"start_date": 1}, ap["applied"]
    got = {r[0]: r[1] for r in con.execute("SELECT deal_id, valid_from FROM deals WHERE deal_id IN ('c1','c2')")}
    assert got == {"c1": None, "c2": "2031-12-27"}, got                # the owner-decided row is never touched
    log = con.execute("SELECT old_terms, new_terms, source FROM deal_change WHERE old_deal_id='c1' AND "
                      "status='repaired'").fetchone()
    assert json.loads(log[0])["valid_from"] == "2031-12-27" and json.loads(log[1])["valid_from"] is None, log
    assert RT.repair_job(con, apply=True, served_only=False, today="2031-03-07")["applied"] == {}, "idempotent"
    # undo puts it back (a row changed since the repair would be left alone)
    assert RT.repair_job(con, apply=True, undo=True)["undone"] == 1
    assert con.execute("SELECT valid_from FROM deals WHERE deal_id='c1'").fetchone()[0] == "2031-12-27"
    assert RT.repair_job(con, apply=True, undo=True)["undone"] == 0
    # (review of #93) a start-date hold lapses once the start date is reached: served again
    RT.mark(con, "c1", "start_date", "start date 2031-12-27: not named by its quotes or the page")
    assert RT.holds(con, ["c1"], "2031-12-26") and RT.holds(con, ["c1"], "2031-12-27") == {}
    assert doubt.doubts(con, ["c1"], "2031-12-28T09:00:00+00:00") == {}


def test_channel_and_code_repaired_from_the_rows_own_words():
    T = RT.text_channel_code
    assert T("$10 off online orders of $58 or more with code TURKEY10", None) == {
        "channel": "online", "code": "TURKEY10", "why": "online: 'online orders' (its own words)"}
    assert T("Free coffee deal for rewards members ordering in the app", None)["channel"] == "app"
    assert T("20% off your next direct website order", "Order directly with code 20offdirect")["code"] == "20OFFDIRECT"
    # a negation never sets online (P075); a dine-in offer keeps in_store and gets its code (P140)
    assert T("Combination plate $27.25", "Specials this month; not for online or take-out orders")["channel"] is None
    got = T("$10 off when you spend $50", "Code ITD10; dine-in or pickup only")
    assert got["channel"] is None and got["code"] == "ITD10", got
    row = {"title": "20% off lane reservations", "summary": "Use code TURKEY20", "channel": "in_store", "code": None}
    # the stored page now shows another well-formed code for the same offer: held, not repaired (P054, P083)
    q = "use code turkey20 for 20% off lane reservations."
    page = "lucky lanes skip to main content use code friday20 for 20% off lane reservations. reserve now & save"
    got = RT.repair_of(row, [q], [page])
    assert got["set"] == {} and "FRIDAY20" in got["hold"], got
    got = RT.repair_of(row, [q], [page.replace("friday20", "turkey20")])
    assert got["set"] == {"code": "TURKEY20"} and got["hold"] is None, got
    # (second review of #93) a garbled code is neither held nor filled: "10OFF" for the page's "10%off", tier codes
    # run together; a stored garbled code is no reason to hold either
    page2 = "10% off use coupon code: 10%off. $3 off new customers use coupon code new3"
    got = RT.repair_of({"title": "10% off", "summary": "Code 10OFF", "channel": "in_store"}, ["10% off"], [page2])
    assert got["hold"] is None, got
    page3 = ("kids eat free every monday! 1 free kids meal with $20 order: code ds1116 2 free kids meals with $40 order: "
             "code ds1117 3 free kids meals with $60 order: code ds1118")
    assert RT.code_mismatch({"code": "DS1116DS1117DS1118"}, ["1 free kids meal with $20 order"], page3) is None
    assert RT.code_mismatch({"code": "10OFF"}, ["10% off"], page2) is None
    # channel narrowed only when the page beside the offer names no other channel; several channels -> any; a row
    # already `any` is never narrowed; no page, no narrowing
    smoothie = {"title": "$5 smoothies until 10am", "summary": "Use promo code VACAY5 in the app", "channel": "in_store"}
    p4 = "$5 smoothies before 10am. use promo code vacay5 in app, online or in-cafe. limited time"
    got = RT.repair_of(smoothie, ["$5 smoothies before 10am"], [p4])
    assert got["set"] == {"code": "VACAY5", "channel": "any"}, got
    assert "channel" not in RT.repair_of(dict(smoothie, channel="any"), ["$5 smoothies before 10am"], [p4])["set"]
    assert "channel" not in RT.repair_of(smoothie, [], [])["set"]
    p5 = "app exclusive: $5 smoothies before 10am with promo code vacay5 in app. download now"
    assert RT.repair_of(smoothie, ["$5 smoothies before 10am"], [p5])["set"] == {"code": "VACAY5", "channel": "app"}
    # the page's prices are its online-ordering menu's (P022, P085)
    menu = ("view menu & order online 15% off online orders friday to sunday special two large pizzas special original "
            "price was $ 35.00 discounted price is $29.75 pizza")
    got = RT.repair_of({"title": "Two large pizzas $29.75", "channel": "in_store"}, ["two large pizzas special"], [menu])
    assert got["set"] == {"channel": "online"}, got
    # the write point fills a row before it is written, on the page it was read from (without one: the code only)
    r = {"title": "10% off online orders", "summary": "Online only; code SAVE10", "channel": "in_store", "code": None}
    assert RT.fill_from_text(dict(r)) == ["code=SAVE10"]
    pg = "deals 10% off online orders, online only, code save10. order now"
    assert sorted(RT.fill_from_text(r, ["10% off online orders"], pg)) == ["channel=online", "code=SAVE10"]
    assert r["channel"] == "online"


def test_review93_app_words_that_do_not_limit_the_offer():
    # Slice's footer, a loyalty challenge, gift cards, "in-store and through the app": no app channel
    for t in ("large cheese pizza & 2 liter soda (917) 555-0100 order on the app we prefer no crazy fees for you or us",
              "members also earn the wing challenge on our mobile app for 25 points! dine in only",
              "gift cards available now via our app! we do catering",
              "$18 lunch from open until 3pm, in-store and through the kettle app only"):
        assert RT._app_in(t) is None, t
    for t in ("$2 off any drink, only in our app", "10% off when you order through the app", "app-only: $5 bowls"):
        assert RT._app_in(t) is not None, t


def test_review93_daily_as_a_dish_word_states_no_days():
    # (review of #93) "daily vegetable" on a Sunday dinner card is not "every day"; "available daily" is
    assert rolling.entry_days("roast turkey dinner. stuffing, daily vegetable, soup $17.49") is None
    assert rolling.entry_days("meatloaf with whipped potato, daily veg, coleslaw $16.49") is None
    assert rolling.entry_days("available daily from 5:00 pm until kitchen close") == list(range(7))
    assert rolling.entry_days("happy hour daily 3-6pm $5 drafts") == list(range(7))
    assert rolling.entry_days("tacos daily!") == list(range(7))
    assert rolling.entry_days("daily specials $5") is None


def test_review93b_undo_restores_a_row_repaired_twice_and_adversarial_titles():
    # (second review of #93) a row whose code AND channel were repaired: undo puts both back, byte-identical
    con = fresh_db()
    con.execute("INSERT INTO deals (deal_id, scope, venue_id, title, summary, items, deal_type, channel, trust, status, "
                "first_seen) VALUES ('o1', 'venue', 'node/7', '10% off online orders', 'Online only; code SAVE10', '[]', "
                "'percent_off', 'in_store', 'stated', 'active', '2031-03-01')")
    # (the channel is narrowed only on the page: its stored text names no other channel beside the offer)
    con.execute("INSERT INTO evidence (deal_id, url, host, kind, quote, page_confirmed, checked_at) VALUES "
                "('o1', ?, 'kettle.test', 'venue_site', '10% off online orders', 1, '2031-03-01')", (HOME,))
    con.execute("INSERT INTO page_snapshot (url, at, text) VALUES (?, '2031-03-06T10:00:00+00:00', ?)",
                (HOME, "the copper kettle deals 10% off online orders, online only, code save10. order now"))
    con.commit()
    before = tuple(con.execute("SELECT * FROM deals WHERE deal_id='o1'").fetchone())
    ap = RT.repair_job(con, apply=True, served_only=False, today="2031-03-07")
    assert ap["applied"] == {"code": 1, "channel": 1}, ap["applied"]
    assert tuple(con.execute("SELECT deal_id, channel, code FROM deals WHERE deal_id='o1'").fetchone()) == ("o1", "online",
                                                                                                    "SAVE10")
    assert RT.repair_job(con, apply=True, undo=True)["undone"] == 1
    assert tuple(con.execute("SELECT * FROM deals WHERE deal_id='o1'").fetchone()) == before
    assert RT.repair_job(con, apply=True, undo=True)["undone"] == 0
    T = RT.text_channel_code
    # not promo codes: a dress code, a postal code; no code-like word without "code"
    for t in ("Dress code: CASUAL, $5 drafts", "Postal code A1B 2C3 deal", "BOGO burgers", "2FOR1 tacos", "HH 3-6pm",
              "Holiday 2026 menu $45", "Call ext. 2041, $20 off"):
        assert T(t, None)["code"] is None, t
    # never online / app: a negation after the phrase, a website mention with no ordering verb, an app store badge,
    # an appetizer, an online menu link
    for t in ("Online orders not accepted for this deal, $10 pizza", "Website orders not eligible, 2 for $20",
              "Cannot be used online, 20% off", "Specials listed on our website", "Download on the App Store; $3 off",
              "$5 app with any entree", "View our online menu: $9 lunch", "Order on site for $2 off"):
        assert T(t, None)["channel"] is None, t
    assert T("Available for dine-in and online orders, code PIE10", None) == {
        "channel": None, "code": "PIE10", "why": "in store and online (its own words)"}


def test_review93c_switch_off_is_main():
    # (review of #93, 2026-12-04) ATLAS_HOLD_TERMS=0 turns off every change, not only the hold: each write point
    # behaves as main does
    os.environ["ATLAS_HOLD_TERMS"] = "0"
    try:
        # today block: the row is written with the mornings read, as before (main), and no row is held
        con = fresh_db()
        hh = "happy hour | $7 wells 04:00 pm - 07:00 pm"
        for d in (FRI, MON):
            text = home_page([hh])
            work = rolling.read_page(con, HOME, text, d, "node/7", home=True)
            res = rolling.write_page(con, work, page_raw=f"<p>{text}</p>", classify_fn=fake_classify,
                                     now=f"{d}T15:00:00+00:00")
            con.commit()
            assert res.get("undated", 0) == 0 and res["stored"] >= 1, res
        assert len(holds.every(con, 'hold_terms:')) == 0
        # a closure not yet begun moves the start date (main's apply_closure)
        con = fresh_db()
        con.execute("INSERT INTO deals (deal_id, scope, venue_id, title, items, deal_type, days, trust, status, "
                    "first_seen) VALUES ('d1', 'venue', 'node/7', 'Rib plate $17, Fri', '[]', 'special', '[4]', "
                    "'stated', 'active', '2031-03-01')")
        con.execute("INSERT INTO meta VALUES (?, ?)", (discover.CLOSURE_META + "node/7", json.dumps(
            {"from": "2031-12-25", "to": "2031-12-26", "quote": "closed december 25-26", "url": HOME})))
        assert discover.apply_closure(con, "node/7", "2031-03-07") == 1
        # the write point fills no code / channel; a page-set rewrite to no days is not held as an erasure
        con = fresh_db()
        _write(con, "c1", None, quote="10% off online orders, online only, code save10",
               page="deals 10% off online orders, online only, code save10. order now",
               title="10% off online orders, code SAVE10")
        assert tuple(con.execute("SELECT channel, code FROM deals WHERE deal_id='c1'").fetchone()) == ("in_store", None)
        page = "today's specials: monday 5 free wings. get 5 free wings with the purchase of 10 wings. dine in only."
        _write(con, "w1", [0], quote="monday 5 free wings", page=page, title="5 free wings, Mon")
        _write(con, "w1", None, fixed=True, extractor="pageset:abc:sonnet", basis=["days_unstated"],
               quote="get 5 free wings with the purchase of 10 wings", page=page, title="5 free wings")
        assert con.execute("SELECT days FROM deals WHERE deal_id='w1'").fetchone()[0] is None
        # the parser keeps the reading's regular prices
        row = rolling.raw_row({"name": "The Copper Kettle", "venue_id": "node/7"}, HOME, {"text": "$ 8 misguided marg"},
                              {"items": [{"name": "misguided marg", "price": 8.0, "regular_price": 9.0}]},
                              {"days": [4], "start_time": None, "end_time": None, "valid_from": None,
                               "valid_to": None}, "x1")
        assert row["items"][0]["regular_price"] == 9.0, row["items"]
    finally:
        os.environ.pop("ATLAS_HOLD_TERMS", None)


def test_review93c_channel_needs_the_page_to_name_it_and_booking_is_not_redemption():
    # (review of #93, 2026-12-04) a page that names no channel beside the offer is no confirmation
    r = {"title": "Bagel deal", "summary": "Order through the app for $5 off", "channel": "in_store"}
    assert "channel" not in RT.repair_of(r, ["bagel deal $5 off"], ["bagel deal $5 off. hours 6am-2pm"])["set"]
    # an in-person place in its own words names every channel (Einstein Bros)
    t = RT.text_channel_code("Free bagel", "Order in the bakery, online or in the app")
    assert t["channel"] is None and "in store and online" in t["why"], t
    # booking or reserving online is how to reserve an in-person offer, not where it is redeemed
    for x in ("DIY class with mimosas, book online", "Draft party, reservations via our website",
              "Bottomless brunch, online booking required", "Lanes $10 an hour, booked online"):
        assert RT.text_channel_code(x, None)["channel"] is None, x
    assert RT.text_channel_code("10% off when you order from our website", None)["channel"] == "online"


def test_review93c_kind_subset_holds_nothing_and_undo_lifts_the_jobs_holds():
    con = fresh_db()
    con.execute("INSERT INTO deals (deal_id, scope, venue_id, title, summary, items, deal_type, channel, trust, status, "
                "first_seen) VALUES ('h1', 'venue', 'node/7', '20% off lanes', 'Use code TURKEY20 for 20% off lane "
                "reservations', '[]', 'percent_off', 'in_store', 'stated', 'active', '2031-03-01')")
    con.execute("INSERT INTO evidence (deal_id, url, host, kind, quote, page_confirmed, checked_at) VALUES "
                "('h1', ?, 'kettle.test', 'venue_site', 'use code turkey20 for 20% off lane reservations', 1, "
                "'2031-03-01')", (HOME,))
    con.execute("INSERT INTO page_snapshot (url, at, text) VALUES (?, '2031-03-06T10:00:00+00:00', ?)",
                (HOME, "bowling specials: use code friday20 for 20% off lane reservations. book now"))
    con.commit()
    got = RT.repair_job(con, apply=True, kinds=("start_date",), served_only=False, today="2031-03-07")
    assert got["counts"]["channel_held"] == 1 and not got["applied"], got
    assert holds.row_key(con, 'hold_terms:h1') is None
    got = RT.repair_job(con, apply=True, served_only=False, today="2031-03-07")
    assert got["applied"] == {"channel_held": 1}, got["applied"]
    assert RT.repair_job(con, apply=False, undo=True)["holds_lifted"] == 1
    assert holds.row_key(con, 'hold_terms:h1') is not None   # (dry run)
    assert RT.repair_job(con, apply=True, undo=True)["holds_lifted"] == 1
    assert holds.row_key(con, 'hold_terms:h1') is None
    # another job's hold is never replaced, so undo never lifts it
    RT.mark(con, "h1", "days_quote", "held by hold-row-terms", "2031-03-07T00:00:00+00:00")
    RT.repair_job(con, apply=True, served_only=False, today="2031-03-07")
    assert RT.repair_job(con, apply=True, undo=True)["holds_lifted"] == 0
    assert json.loads(holds.row_key(con, 'hold_terms:h1')[0])["cause"] == "days_quote"


def test_review93c_a_coupon_lists_neighbouring_code_and_channel_are_not_the_offers():
    # (review of #93, 2026-12-04) "label code: X  offer" lists: the text after one offer is the next coupon's code,
    # the text above it the previous coupon's channel words
    page = ("coupons wonton soup code: ws35 free wonton soup (qt.) on purchase over $35 egg drop soup code: ed35 free "
            "egg drop soup on purchase over $35 online deal code: 30off 30% off your orders online milk tea code: mt25 "
            "milk tea (1) on purchase over $25")
    assert RT.channel_code(["free wonton soup (qt.) on purchase over $35"], page) == {"channel": None, "code": None,
                                                                                    "why": None}
    assert RT.channel_code(["milk tea (1) on purchase over $25"], page)["channel"] is None
    assert RT.channel_code(["30% off your orders online"], page)["channel"] == "online"
    # several codes in the offer's own line: which is this row's is not stated
    q = "use promo code volume5% or volume10% at checkout."
    assert RT.channel_code([q], "volume discounts " + q)["code"] is None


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
