"""Offline tests for one-day specials (2026-12-21; atlas/one_day.py, its hook in writer.write_local, the renewal in
`jobs row-check`, `jobs one-day`; docs/DECISIONS.md "A special listed under a date is stored for that date").

Fixture rows and pages are invented. No network, no model: the checker's model call is a stub.

    .venv/bin/python tests/atlas/test_one_day.py
"""
import _nomodel  # noqa: F401  first: no test reaches a model (tests/atlas/_nomodel.py)
import json
import os
import sys
import tempfile
from datetime import date, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TMP = Path(tempfile.mkdtemp(prefix="atlas_oneday_"))
os.environ["DEALFINDER_ATLAS_DB"] = str(TMP / "atlas0.db")
os.environ["ATLAS_REST_FILE"] = str(TMP / "rests.json")
os.environ["ATLAS_OSM_EXTRACT"] = "0"
for k in ("DEALFINDER_PUBLIC", "ATLAS_ROW_CHECK", "ATLAS_ONE_DAY"):
    os.environ.pop(k, None)
sys.path.insert(0, str(ROOT))

import socket  # noqa: E402


def _no_socket(*a, **k):
    raise OSError("no network in tests")


socket.create_connection = _no_socket

from dealfinder.atlas import holds, lineage, not_deal as N, one_day as O, page_set, rank, row_check as RC, store  # noqa: E402
from dealfinder.atlas import writer  # noqa: E402

SITE = "https://kettle.test/specials"
MON = date(2026, 12, 21)
LIST = ("the copper kettle order , opens in a new tab menu specials monday december 21st half off wings 04:00 pm - 08:00 pm "
        "wednesday december 23rd live trivia 07:00 pm - 09:00 pm $12 basic burger with fries 11:00 am - 09:00 pm "
        "wine wednesday! half off bottles every wednesday 11:00 am - 09:00 pm "
        "thursday december 24th $5 house wine 04:00 pm - 06:00 pm friday december 25th $5 house wine 04:00 pm - 06:00 pm "
        "reserve , opens in a new tab")
BURGER = "$12 basic burger with fries"
_n = [0]


def at(d: date) -> str:
    return f"{d.isoformat()}T18:00:00+00:00"


def dates(days, quote, text, read=MON):
    ds, why = O.decide({"days": days}, [quote], text, read)
    return [d.isoformat() for d in ds] or why


def fresh_db():
    _n[0] += 1
    store.DB = TMP / f"atlas{_n[0]}.db"
    os.environ["DEALFINDER_ATLAS_DB"] = str(store.DB)
    con = store.connect()
    con.execute("INSERT INTO venues (venue_id, name, norm_name, amenity, lat, lon, cell, website, addr, source) VALUES "
                "('node/7', 'The Copper Kettle', 'copper kettle', 'bar', 40.7845, -73.9775, ?, ?, '100 Main St', 'osm')",
                (store.cell_of(40.7845, -73.9775), "https://kettle.test/"))
    con.commit()
    return con


def keep(con, text, day):
    h = lineage.put_snapshot(con, text, None, at(day))
    con.execute("INSERT OR REPLACE INTO page_read (url, hash, owner, read_at, first_read, job, chars) VALUES "
                "(?,?,?,?,?,?,?)", (SITE, h, "node/7", at(day), at(day), "refresh", len(text)))
    con.commit()


def write(con, title="$12 basic burger with fries on Wednesdays", days=(2,), quote=BURGER, text=LIST, day=MON,
          start="11:00", end="21:00", did=None, **kw):
    row = {"scope": "venue", "venue_id": "node/7", "title": title, "summary": title, "deal_type": "special",
           "items": [{"name": "basic burger", "price": 12.0, "regular_price": None}], "days": list(days) if days else None,
           "start_time": start, "end_time": end, "price": 12.0, "trust": "confirmed", "status": "active",
           "found_by": "screen:test", "channel": "in_store", **kw}
    if did:
        row["deal_id"] = did
    d = writer.write_local(con, row, {"basis": ["special_price"], "daypart": ["lunch"]},
                           [{"url": SITE, "kind": "venue_site", "quote": quote, "page_confirmed": 1}], source="screen:test",
                           page_text=text, page_url=SITE, fetched_at=at(day))
    con.commit()
    return d


def deal(con, did):
    return dict(con.execute("SELECT * FROM deals WHERE deal_id=?", (did,)).fetchone())


def hold_failed(con, did, why="days do not match the text (one dated entry)"):
    N._mark(con, did, {"class": RC.FAILED, "why": "row check: " + why}, RC.SOURCE)
    con.commit()


def answer(ok=True):
    def ask(*a, **k):
        return ({"stated": True, "class": "deal", "prices_right": True, "days_right": ok, "hours_right": True,
                 "missing_condition": None, "foreign_condition": None, "current": True, "real": True, "note": "ok" if ok else "one date"}, {"cost_usd": 0})
    return ask


# ---------------------------------------------------------------- the page
def test_a_dated_entry_gives_its_date():
    assert dates([2], BURGER, LIST) == ["2026-12-23"]
    assert dates(None, BURGER, LIST) == ["2026-12-23"]
    assert dates([0], "half off wings 04:00 pm", LIST) == ["2026-12-21"]
    # a quote kept from an earlier week's read, with that week's heading: the words are placed on today's page
    assert dates([0], "monday december 14th half off wings 04:00 pm - 08:00 pm", LIST) == ["2026-12-21"]
    assert dates([2], "20% off all drinks for guests", "putts and pints wednesday, december 23, 2026 6:30 pm 9:00 pm "
                 "20% off all drinks for guests view event") == ["2026-12-23"]


def test_several_dates_only_when_the_span_says_them():
    assert dates([3, 4], "$5 house wine 04:00 pm", LIST) == ["2026-12-24", "2026-12-25"]
    assert dates([2, 3, 4], "$5 house wine 04:00 pm", LIST) == "day_not_listed"
    assert dates([3], "$5 house wine 04:00 pm", LIST) == ["2026-12-24"]
    gap = "specials monday december 21st $9 flights all night friday december 25th $9 flights all night"
    assert dates(None, "$9 flights all night", gap) == "dates_not_a_span"
    assert dates([0, 4], "$9 flights all night", gap) == ["2026-12-21", "2026-12-25"]


def test_recurring_words_and_weeks_are_not_one_day():
    assert dates([2], "wine wednesday! half off bottles", LIST) == "recurring"
    assert dates([2], "half off bottles every wednesday", LIST) == "recurring"
    two = "events wednesday, december 23 $6 pints for trivia teams wednesday, december 30 $6 pints for trivia teams"
    assert dates([2], "$6 pints for trivia teams", two) == "listed_weekly"
    # last week's entry still on the page beside this week's
    past = two.replace("december 30", "december 16")
    assert dates([2], "$6 pints for trivia teams", past) == "listed_weekly"
    also = "tacos and tequila $3 street tacos all day | tuesday december 22nd $3 street tacos all day"
    assert dates([1], "$3 street tacos all day", also) == "also_undated"


def test_ranges_post_dates_and_other_dates_are_refused():
    r = "winter menu sunday, december 20 - sunday, january 3 $20 raclette plate at the bar"
    assert dates([6], "$20 raclette plate at the bar", r) == "also_undated"
    r = "monday, december 21 winter menu december 20 to january 3 $20 raclette plate at the bar"
    assert dates([0], "$20 raclette plate at the bar", r) == "range"
    r = "monday, december 21 $20 raclette plate at the bar valid through december 31"
    assert dates([0], "$20 raclette plate at the bar", r) == "range"
    r = "posted monday, december 21, 2026 our new $20 raclette plate at the bar"
    assert dates([0], "$20 raclette plate at the bar", r) == "also_undated"
    # a menu's date with no weekday says nothing about the day of an offer
    assert dates([0], "$20 raclette plate at the bar", "menu december 21 $20 raclette plate at the bar") == "no_date"
    # a weekday that is not the date's (another year's page) is never guessed at
    assert dates([2], "$20 raclette plate at the bar", "wednesday, december 22 $20 raclette plate at the bar") == \
        "also_undated"
    assert dates([5], "off all bottles tonight", "saturday 1/2 off all bottles tonight", date(2026, 12, 30)) != \
        ["2027-01-02"]
    assert dates([3], BURGER, LIST) == "weekday_mismatch"
    assert dates([2], BURGER, LIST, date(2026, 12, 26)) == "past"
    assert dates([2], "$40 lobster dinner for two", LIST) == "not_placed"


# ---------------------------------------------------------------- the words
def test_words_say_the_date():
    w = [date(2026, 12, 23)]
    assert O.said("$6 margs on Wednesdays, 4-7pm", w, True) == "$6 margs Wed Dec 23, 4-7pm"
    assert O.said("$6 margs, Wed 4-7pm", w, True) == "$6 margs, Wed Dec 23, 4-7pm"
    assert O.said("Wine Wednesdays: half off", w, True) == "Wine Wednesday: half off, Wed Dec 23"
    assert O.said("$1 wings on Wednesday, dine-in only", w, True) == "$1 wings Wed Dec 23, dine-in only"
    assert O.said("Half off wine, listed for Wednesday December 16th.", w) == "Half off wine, listed Wed Dec 23."
    assert O.said("$6 margs", w) == "$6 margs"
    long = "a very long special name that goes on " * 4 + ", Wed 4-7pm"
    got = O.said(long, w, True, cap=110)
    assert len(got) <= 110 and got.endswith("Wed Dec 23, 4-7pm"), got
    assert O.label([date(2026, 12, 22), date(2026, 12, 23)]) == "Dec 22-23"
    assert O.label([date(2026, 12, 30), date(2027, 1, 1)]) == "Dec 30, Jan 1"


# ---------------------------------------------------------------- the write point
def test_new_row_is_stored_for_its_date_and_served_only_then():
    con = fresh_db()
    did = write(con)
    d = deal(con, did)
    assert (d["valid_from"], d["valid_to"]) == ("2026-12-23", "2026-12-23") and "Wed Dec 23" in d["title"], d
    assert json.loads(d["days"]) == [2]
    from dealfinder.atlas import windows
    d = windows._with_tags(con, [d])[0]
    v = dict(con.execute("SELECT * FROM venues").fetchone())
    assert rank.time_status(d, v, datetime(2026, 12, 23, 12))["status"] in ("on_now", "unconfirmed")
    assert rank.time_status(d, v, datetime(2026, 12, 30, 12)) is None


def test_switch_off_and_stored_weekly_rows_are_left_alone():
    con = fresh_db()
    os.environ["ATLAS_ONE_DAY"] = "0"
    try:
        did = write(con)
    finally:
        os.environ.pop("ATLAS_ONE_DAY")
    assert deal(con, did)["valid_to"] is None
    assert write(con, did=did) == did and deal(con, did)["valid_to"] is None      # an existing weekly row: not touched


def test_a_later_read_moves_the_date_and_a_standing_statement_ends_it():
    con = fresh_db()
    did = write(con)
    nxt = LIST.replace("december 23rd", "december 30th").replace("monday december 21st", "monday december 28th")
    write(con, did=did, text=nxt, day=date(2026, 12, 25))
    d = deal(con, did)
    assert d["valid_to"] == "2026-12-30" and "Wed Dec 30" in d["title"], d
    write(con, did=did, text="specials " + BURGER + " every wednesday wednesday december 30th trivia", day=date(2026, 12, 28))
    d = deal(con, did)
    assert d["valid_to"] is None and "Wednesdays" in d["title"] and O.mark_of(con, did) is None, d
    assert not con.execute("SELECT 1 FROM tags WHERE value=?", (O.LISTED,)).fetchone()


def test_a_listed_date_keeps_the_holiday_hedge():
    d = {"title": "Fish fry, Fri Dec 25", "days": [4], "valid_from": "2026-12-25", "valid_to": "2026-12-25",
         "tags": {"basis": ["special_price"]}}
    assert rank.holiday_doubt(d, date(2026, 12, 25)) is None
    d["tags"]["basis"].append(O.LISTED)
    assert rank.holiday_doubt(d, date(2026, 12, 25))


def test_page_set_compares_the_weekday_offer():
    con = fresh_db()
    did = write(con)
    r = next(r for r in page_set.page_rows(con, SITE) if r["deal_id"] == did)
    assert r["valid_to"] is None and r["title"].endswith("on Wednesdays")
    assert deal(con, did)["valid_to"] == "2026-12-23"


# ---------------------------------------------------------------- renewal, repair
def test_renew_moves_the_row_and_brings_back_one_that_ran_out():
    con = fresh_db()
    keep(con, LIST, MON)
    did = write(con)
    assert O.renew(con) == {}
    keep(con, LIST.replace("december 23rd", "december 30th"), date(2026, 12, 24))
    con.execute("UPDATE deals SET status='expired' WHERE deal_id=?", (did,))
    con.execute("INSERT OR REPLACE INTO meta VALUES (?, 'past_valid_to')", (f"rej:{did}",))
    assert O.renew(con) == {"renewed": 1}
    d = deal(con, did)
    assert (d["status"], d["valid_to"]) == ("active", "2026-12-30") and "Dec 30" in d["title"] and "23" not in d["title"]
    assert O.renew(con) == {}
    # a row someone else retired stays retired
    con.execute("UPDATE deals SET status='rejected' WHERE deal_id=?", (did,))
    keep(con, LIST.replace("december 23rd", "january 6th"), date(2026, 12, 31))
    assert O.renew(con) == {} and deal(con, did)["status"] == "rejected"


def held_row(con, **kw):
    os.environ["ATLAS_ONE_DAY"] = "0"
    try:
        did = write(con, **kw)
    finally:
        os.environ.pop("ATLAS_ONE_DAY")
    hold_failed(con, did)
    return did


def test_repair_plans_applies_checks_and_undoes():
    con = fresh_db()
    keep(con, LIST, MON)
    did = held_row(con)
    other = held_row(con, title="$5 wine with a wrong price", quote="$5 house wine 04:00 pm", days=(3,), start="16:00",
                     end="18:00")
    hold_failed(con, other, "prices do not match the text; days do not match the text (x)")
    before, n = deal(con, did), con.total_changes
    p = O.plan(con, MON)
    assert con.total_changes == n, "a dry run writes nothing"
    assert [(x["deal_id"], x["action"], x.get("dates")) for x in p] == [(did, "date", ["2026-12-23"])], p
    assert O.plan(con, date(2026, 12, 24))[0]["reason"] == "past"
    log = str(TMP / "undo.jsonl")
    hold = holds.get(con, N.HOLD_KEY, did)
    assert O.apply(con, p, log) == 1
    assert RC._mark_of(con, did)["class"] == RC.PENDING                      # still held: the check decides
    r = RC.settle(con, [did], asker=answer(), workers=1)
    assert r["pass"] == 1 and RC._mark_of(con, did) is None and deal(con, did)["valid_to"] == "2026-12-23"
    assert O.undo(con, log) == {"undone": 1}
    after = deal(con, did)
    assert {k: after[k] for k in O._COLS} == {k: before[k] for k in O._COLS}
    assert json.loads(holds.get(con, N.HOLD_KEY, did))["class"] == json.loads(hold)["class"] == RC.FAILED
    assert O.mark_of(con, did) is None


def test_a_failed_check_keeps_the_row_held():
    con = fresh_db()
    keep(con, LIST, MON)
    did = held_row(con)
    O.apply(con, O.plan(con, MON), str(TMP / "undo2.jsonl"))
    r = RC.settle(con, [did], asker=answer(False), workers=1)
    assert r["fail"] == 1 and RC._mark_of(con, did)["class"] == RC.FAILED


def test_repair_does_not_double_a_served_offer():
    con = fresh_db()
    keep(con, LIST, MON)
    held_row(con)
    twin = write(con, title="Burger and fries $12", did="abcdabcdabcdabcd")
    holds.drop(con, N.HOLD_KEY, twin)
    con.commit()
    assert [x["reason"] for x in O.plan(con, MON)] == ["same_offer_stored"]


def test_the_check_sees_every_date():
    con = fresh_db()
    far = LIST.replace("friday december 25th", "x " * 900 + "friday december 25th")
    keep(con, far, MON)
    did = write(con, title="$5 house wine", quote="$5 house wine 04:00 pm", days=(3, 4), text=far, start="16:00", end="18:00")
    assert deal(con, did)["valid_to"] == "2026-12-25"
    assert "friday december 25th $5 house wine" in RC.unit_for(con, did)["body"]


if __name__ == "__main__":
    fns = [v for k, v in list(globals().items()) if k.startswith("test_") and callable(v)]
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
