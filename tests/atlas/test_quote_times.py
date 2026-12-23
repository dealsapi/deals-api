#!/usr/bin/env python3
"""Days and hours from the row's own quote lines (2026-11-30; atlas/quote_times.py; docs/DECISIONS.md "Days and hours
from the row's own quote lines"): the pure reading (the ingest write point, ATLAS_QUOTE_TIMES, was removed 2026-12-08) and the
store-only backfill `jobs quote-times` (dry run, apply with a log, undo).

Offline (a socket guard), invented venues, a temp DB; the model is never called.

    .venv/bin/python tests/atlas/test_quote_times.py
"""
import _nomodel  # noqa: F401  first: no test reaches a model (tests/atlas/_nomodel.py)
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TMP = Path(tempfile.mkdtemp(prefix="atlas_qt_"))
os.environ["DEALFINDER_ATLAS_DB"] = str(TMP / "atlas.db")
os.environ["ATLAS_REST_FILE"] = str(TMP / "rests.json")
os.environ["ATLAS_OSM_EXTRACT"] = "0"
os.environ["ATLAS_PAGE_SET_LOG"] = "0"
for k in ("DEALFINDER_PUBLIC",):
    os.environ.pop(k, None)
sys.path.insert(0, str(ROOT))

import socket  # noqa: E402

_connect = socket.socket.connect


def _guard(self, addr):
    if isinstance(addr, tuple) and addr and str(addr[0]) not in ("127.0.0.1", "::1", "localhost"):
        raise AssertionError(f"network connection attempted: {addr}")
    return _connect(self, addr)


socket.socket.connect = _guard

from dealfinder.atlas import discover, page_set, quote_times as Q, store, windows  # noqa: E402


def row(title, days=None, st=None, en=None, items=None, summary=None):
    return {"title": title, "summary": summary, "items": items or [], "days": days, "start_time": st, "end_time": en}


# ---------------------------------------------------------------- the pure reading

def test_one_unambiguous_window_is_read():
    w = Q.window_of(["available monday - friday 4:30-6:30 pm nosh welsh rarebit $5"], row("Happy hour: $5 nosh"))
    assert (w["days"], w["start"], w["end"], w["refuse"]) == ([0, 1, 2, 3, 4], "16:30", "18:30", None), w
    w = Q.window_of(["monday & wednesday kava happy hour 6pm to 9pm, both nights. half off kava."],
                    row("Half-off kava happy hour"))
    assert (w["days"], w["start"], w["end"]) == ([0, 2], "18:00", "21:00"), w
    w = Q.window_of(["happy hour every day, 4pm - 8pm"], row("Happy hour: $7 drafts"))
    assert w["daily"] and (w["start"], w["end"]) == ("16:00", "20:00"), w
    w = Q.window_of(["late night happy hour every night from 9pm to close $6 house liquor"],
                    row("Late night happy hour: $6 house liquor"))
    assert w["daily"] and (w["start"], w["end"]) == ("21:00", None), w


def test_ambiguous_windows_are_refused():
    hh = row("Happy hour: $5 beers, half-price bottles of wine, $10 cocktails")
    cases = {
        "two_windows": ["specials happy hour monday - friday 4pm - 8pm monday 1/2 price bottles of wine",
                        "happy hour runs 5-6pm daily. sunday happy hour runs all day! $10 cocktails",
                        "saturday: $5 beers sunday: happy hour 9:30am-2:30pm",
                        "happy hour 5pm - 7pm and 10pm 'til closing $5 beers"],
        "date": ["monday, november 16 11 am - 9:30 pm $5 beers", "happy hour 4-7pm through december $5 beers",
                 "$5 beers on thanksgiving eve 9pm til close", "happy hour this saturday 4-7pm $5 beers"],
        "except": ["half off apps except fridays 4-7pm", "4 pm to 6 pm every other day: $5 beers"],
        "opening_hours": ["open daily 4pm - 2am | happy hour til 8pm $5 beers",
                          # (review of #98) an "hours:" label and a kitchen's close are the venue's, not the offer's
                          "hours: mon-fri 11am-10pm happy hour $5 beers",
                          "happy hour $5 beers 4-7pm, kitchen closes at 10pm"],
        "page_chrome": ["claim a free drink directions tues-sat 5pm-close copyright"],
        # (review of #98, the 11-30 dry run) an event's time is not the offer's
        "event": ["college thursday $5 beers $10 cocktails specials + live djs 9pm-close",
                  "trivia night $5 beers 8pm-10pm"],
        # (review of #98, the 11-30 dry run) a list whose times trail each day's block: the line's opening span is
        # the day before's
        "leading_span": ["3-6 pm fri the happy hour $5 beers", "4pm - 7pm happy hour saturdays $5 beers"],
    }
    for why, lines in cases.items():
        for ln in lines:
            r = Q.window_of([ln], hh if why != "page_chrome" else row("Claim a free drink"))
            assert r["refuse"] == why, (why, ln, r)


def test_the_window_must_be_this_rows_offer():
    # another offer's window in the same line or clause: refused
    r = Q.window_of(["$10 beer, shot & 6 wings · $1 wings 5-8 pm (min. 6)"], row("$10 beer, shot and 6 wings"))
    assert r["refuse"] == "other_offer", r
    r = Q.window_of(["wednesday 2-for-1 cocktails 5-8 pm · $20 steak frites"], row("Wednesday $20 steak frites"))
    assert r["refuse"] == "other_offer", r
    r = Q.window_of(["thursday all drafts $ 4 we also offer all you can eat pizza from 6-10pm for $19.99"],
                    row("$4 all drafts on Thursdays"))
    assert r["refuse"] == "other_offer", r
    r = Q.window_of(["friday happy hour 3pm-7pm and $11 small and $21 large fried shrimp baskets"],
                    row("Small fried shrimp basket $11, large $21 on Fridays"))
    assert r["refuse"] == "other_offer", r                      # a period the row does not name
    # a window line naming nothing of the row: refused
    r = Q.window_of(["exclusive 10% off league members", "we are here every monday - friday 2pm to 6pm"],
                    row("10% off for league members"))
    assert r["refuse"] == "unowned_window", r
    r = Q.window_of(["exclusive 10% off league members", "happy hour is every monday - friday 2pm to 6pm"],
                    row("10% off for league members"))
    assert r["refuse"] == "other_offer", r                      # a happy hour the row is not
    # the row's own period word owns a price-less window line
    r = Q.window_of(["bites starting at $6 · spirits from $6", "happy hour: mon - fri 3:30 pm - 6:30 pm"],
                    row("Happy hour: bites from $6, spirits from $6"))
    assert (r["refuse"], r["days"], r["start"], r["end"]) == (None, [0, 1, 2, 3, 4], "15:30", "18:30"), r
    # days are taken only with a clock span in the same clause
    r = Q.window_of(["aperitivo hour: 5:00pm - 6:30pm | tue - sat | drinks $12 bites $12"],
                    row("Aperitivo hour: $12 drinks and bites"))
    assert (r["refuse"], r["days"], r["start"]) == (None, None, "17:00"), r
    r = Q.window_of(["come for trivia night on tuesdays, $5 burger at happy hour"], row("$5 burger at happy hour"))
    assert r["refuse"] == "no_window", r


def test_fill_never_overwrites_and_refuses_a_disagreement():
    lines = ["happy hour mon-fri 4-7pm $5 beers"]
    p, why = Q.fill(row("Happy hour $5 beers"), {"days_unstated", "hours_unstated"}, lines)
    assert why is None and p == {"days": [0, 1, 2, 3, 4], "start_time": "16:00", "end_time": "19:00"}, (p, why)
    # NULL days without the marker mean every day (stated): days are not filled; hours are
    p, why = Q.fill(row("Happy hour $5 beers"), set(), lines)
    assert why == "disagrees_with_stored" or p == {"start_time": "16:00", "end_time": "19:00"}, (p, why)
    # the missing end of a row whose start is the quote's
    p, why = Q.fill(row("Happy hour $5 beers", "[0, 1, 2, 3, 4]", "16:00"), set(), lines)
    assert why is None and p == {"end_time": "19:00"}, (p, why)
    # stored days or hours the quote contradicts: refused, nothing filled
    assert Q.fill(row("Happy hour $5 beers", "[0]"), set(), lines) == ({}, "disagrees_with_stored")
    assert Q.fill(row("Happy hour $5 beers", "[0, 1, 2, 3, 4]", "17:00"), set(), lines) == ({}, "disagrees_with_stored")
    # nothing empty: nothing to do
    assert Q.fill(row("Happy hour $5 beers", "[0]", "16:00", "19:00"), set(), lines) == ({}, "nothing_empty")


def test_reconcile_does_not_fill_hours_from_the_quote():
    """2026-12-08: the write point that did (ATLAS_QUOTE_TIMES) was removed (tag parked/quote-times-write-point)."""
    def run():
        d = {"title": "$5 drafts", "summary": None, "items": [{"name": "drafts", "price": 5}], "days": [0, 1, 2, 3, 4],
             "start_time": None, "end_time": None, "scope": "venue", "valid_from": None, "valid_to": None}
        discover.reconcile(d, [{"url": "https://bar.example/", "quote": "drafts $5 monday - friday 4pm - 7pm",
                                "kind": "venue_site"}])
        return d
    off = run()
    assert off["start_time"] is None and "hours_unstated" in off["_markers"], off


# ---------------------------------------------------------------- the backfill

def _venue(con, vid, name):
    con.execute("INSERT OR REPLACE INTO venues (venue_id,name,norm_name,lat,lon,cell,source,fetched_at) "
                "VALUES (?,?,?,?,?,?,'osm',?)", (vid, name, store.norm(name), 40.7301, -73.9901,
                                                 store.cell_of(40.7301, -73.9901), store.now_iso()))


def _deal(con, vid, title, quote, days=None, st=None, en=None, basis=("time_limited",), found_by="screen:test",
          items=None):
    d = {"scope": "venue", "venue_id": vid, "title": title, "items": items or [], "deal_type": "happy_hour",
         "days": days, "start_time": st, "end_time": en, "trust": "confirmed", "found_by": found_by}
    did = store.upsert_deal(con, d, {"daypart": ["happy_hour"], "basis": list(basis)},
                            [{"url": f"https://{vid.replace('/', '')}.example/", "kind": "venue_site", "quote": quote}])
    con.execute("UPDATE deals SET found_by=? WHERE deal_id=?", (found_by, did))
    windows.write_windows(con, did)
    con.execute("INSERT OR REPLACE INTO deal_tier (deal_id, tier, reasons, src, rule_v, at) VALUES (?,?,?,?,?,?)",
                (did, "stated", "[]", "page", 10, store.now_iso()))
    return did


def test_backfill_dry_run_apply_and_undo():
    con = store.connect()
    for i in range(1, 7):
        _venue(con, f"node/qt{i}", f"QT Bar {i}")
    fill = _deal(con, "node/qt1", "Happy hour $5 drafts", "happy hour drafts $5 monday - friday 4pm - 7pm",
                 basis=("time_limited", "days_unstated", "hours_unstated"))
    refuse = _deal(con, "node/qt2", "Happy hour $6 wells", "$6 wells monday - friday 4-7pm, saturday 2-5pm $6 wells",
                   basis=("time_limited", "hours_unstated"))
    parser = _deal(con, "node/qt3", "Happy hour $4 beers", "happy hour $4 beers mon-fri 3-6pm",
                   basis=("time_limited", "days_unstated"), found_by="rolling:qt3.example/specials")
    owner = _deal(con, "node/qt4", "Happy hour $7 wine", "happy hour $7 wine mon-fri 3-6pm",
                  basis=("time_limited", "days_unstated"))
    con.execute("INSERT INTO deal_override (at, deal_id, venue_id, status, reason, by) VALUES (?,?,?,?,?,?)",
                (store.now_iso(), owner, "node/qt4", "restore", "test", "owner"))
    full = _deal(con, "node/qt5", "Happy hour $3 tacos", "happy hour $3 tacos mon-fri 3-6pm", days=[0, 1, 2, 3, 4],
                 st="15:00", en="18:00")
    menu = _deal(con, "node/qt6", "$9 burger", "burger $9 daily 11am-10pm", basis=("menu_price",))
    con.commit()
    tier_before = con.execute("SELECT * FROM deal_tier ORDER BY deal_id").fetchall()

    dry = Q.backfill(con, "dry-run")
    plan = {d["deal_id"]: d for d in Q.plan(con)}
    assert dry["fill"] == 1 and plan[fill]["action"] == "fill", dry
    assert plan[fill]["patch"] == {"days": [0, 1, 2, 3, 4], "start_time": "16:00", "end_time": "19:00"}, plan[fill]
    assert plan[refuse]["action"] == "refuse" and plan[refuse]["reason"] == "two_windows", plan[refuse]
    assert plan[parser]["reason"] == "parser_row" and plan[owner]["reason"] == "owner_decided", plan
    assert plan[menu]["reason"] == "menu_or_everyday" and full not in plan, plan
    assert con.execute("SELECT start_time FROM deals WHERE deal_id=?", (fill,)).fetchone()[0] is None   # dry: no write

    log = TMP / "qt.jsonl"
    try:
        Q.backfill(con, "apply")
        raise AssertionError("apply without a log must be refused")
    except SystemExit:
        pass
    app = Q.backfill(con, "apply", log=str(log))
    assert app["fill"] == 1, app
    r = con.execute("SELECT days, start_time, end_time FROM deals WHERE deal_id=?", (fill,)).fetchone()
    assert (json.loads(r[0]), r[1], r[2]) == ([0, 1, 2, 3, 4], "16:00", "19:00"), tuple(r)
    marks = {v for (v,) in con.execute("SELECT value FROM tags WHERE deal_id=? AND dim='basis'", (fill,))}
    assert not marks & {"days_unstated", "hours_unstated"}, marks
    w = con.execute("SELECT days_basis, hours_basis, start_time FROM time_window WHERE deal_id=? AND ord=0",
                    (fill,)).fetchone()
    assert tuple(w) == ("stated", "stated", "16:00"), tuple(w)
    ch = con.execute("SELECT status, source FROM deal_change WHERE old_deal_id=?", (fill,)).fetchall()
    assert ("backfilled", "quote-times") in [tuple(c) for c in ch], ch
    lines = [json.loads(x) for x in open(log)]
    assert len(lines) == 1 and lines[0]["before"]["start_time"] is None and lines[0]["after"]["start_time"] == "16:00"
    assert con.execute("SELECT * FROM deal_tier ORDER BY deal_id").fetchall() == tier_before   # no tier touched
    assert Q.backfill(con, "dry-run")["fill"] == 0                                             # idempotent

    und = Q.backfill(con, "undo", log=str(log))
    assert und["undone"] == 1, und
    r = con.execute("SELECT days, start_time, end_time FROM deals WHERE deal_id=?", (fill,)).fetchone()
    assert tuple(r) == (None, None, None), tuple(r)
    marks = {v for (v,) in con.execute("SELECT value FROM tags WHERE deal_id=? AND dim='basis'", (fill,))}
    assert {"days_unstated", "hours_unstated"} <= marks, marks
    assert tuple(con.execute("SELECT hours_basis FROM time_window WHERE deal_id=? AND ord=0", (fill,)).fetchone()) == \
        ("unstated",)
    # an undo leaves a row another writer changed since alone
    Q.backfill(con, "apply", log=str(log))
    con.execute("UPDATE deals SET end_time='20:00' WHERE deal_id=?", (fill,))
    con.commit()
    und = Q.backfill(con, "undo", log=str(log))
    assert und.get("changed_since", 0) >= 1 and \
        con.execute("SELECT end_time FROM deals WHERE deal_id=?", (fill,)).fetchone()[0] == "20:00", und


# ---------------------------------------------------------------- window fixes (review of the blind read)

def test_dates_of_one_date_events_and_refusals():
    from datetime import date
    from dealfinder.atlas import window_fixes as F
    t0 = date(2026, 11, 30)
    p, why = F.dates_of({"title": "Christmas dinner to-go, Fri Dec 25 10am-4pm", "days": "[4]"}, [], t0)
    assert why is None and p == {"valid_from": "2026-12-25", "valid_to": "2026-12-25"}, (p, why)
    p, why = F.dates_of({"title": "$1 select pints on Cyber Monday", "days": "[0]"}, ["monday 11/30 $1 select pints"], t0)
    assert why is None and p["valid_from"] == "2026-11-30", (p, why)
    p, why = F.dates_of({"title": "Holiday lunch 11am-3pm, Dec 1-23", "days": None}, [], t0)
    assert p == {"valid_from": "2026-12-01", "valid_to": "2026-12-23"}, (p, why)
    # refused: a weekly offer a calendar shows on one date, a week view, several dates, another weekday, a bound
    assert F.dates_of({"title": "Wing Wednesdays", "days": "[2]"},
                      ["wing wednesdays starting on wednesday november 18th every wednesday 25% off wings"], t0)[1] \
        == "recurring"
    assert F.dates_of({"title": "Happy hour 4-7pm", "days": None}, ["nov 9-15 happy hour"], t0)[1] == "calendar_week"
    assert F.dates_of({"title": "x", "days": "[3]"}, ["thursday dec 3 $5 · thursday dec 10 $5"], t0)[1] == "several_dates"
    assert F.dates_of({"title": "x", "days": "[3]"}, ["friday december 4 $5 pints"], t0)[1] == "weekday_mismatch"
    assert F.dates_of({"title": "Buy one pizza, get one 50% off", "days": None}, ["valid through jan 1 bogo"], t0)[1] \
        == "no_date"
    assert F.dates_of({"title": "x", "valid_to": "2026-12-01"}, ["dec 3"], t0)[1] == "dates_stored"


def test_calendar_date_from_the_one_heading_over_the_quote():
    from datetime import date
    from dealfinder.atlas import window_fixes as F
    t0 = date(2026, 11, 30)
    page = ("specials wednesday december 2nd happy hour 02:30 pm - 06:30 pm thursday december 3rd thirsty thursday "
            "4pk 16oz cans, 2nd 50% off 11:00 am - 11:00 pm friday december 4th happy hour 02:30 pm - 06:30 pm")
    row = {"title": "Thirsty Thursday: 2nd 4-pack 50% off", "days": "[3]"}
    p, why = F.calendar_date(page, ["thirsty thursday 4pk 16oz cans, 2nd 50% off 11:00 am - 11:00 pm"], row, t0)
    assert why is None and p["valid_from"] == "2026-12-03", (p, why)
    # the same line under two headings: a weekly offer the calendar repeats -> no date
    p, why = F.calendar_date(page, ["happy hour 02:30 pm - 06:30 pm"], {"title": "Happy hour", "days": "[2, 4]"}, t0)
    assert why == "under_several_headings", (p, why)


def test_all_night_is_not_all_day_in_the_window_fixes_job():
    from dealfinder.atlas import rank
    d = {"title": "Thursday happy hour all night: $3 draft", "days": [3], "deal_type": "happy_hour"}
    assert rank.says_all_day(d)                                          # main's reading
    with Q.job_rules():
        assert not rank.says_all_day(d) and not rank.all_day(d)
        assert rank.says_all_day({"title": "50% off sake all day"})
    assert rank.says_all_day(d) and not Q.job_rules_on()


def test_windows_the_title_states_are_stored_unless_a_sibling_holds_them():
    d = {"deal_id": "x1", "scope": "venue", "venue_id": "node/w", "title": "Happy hour Mon-Fri 4-7pm and Sat-Sun 1-5pm",
         "summary": None, "days": [5, 6], "start_time": "13:00", "end_time": "17:00", "tags": {"basis": ["time_limited"]}}
    assert len(windows.derive(d)) == 2                                       # main: the title's other window, no sibling
    sib = [("[0, 1, 2, 3, 4]", "16:00", "19:00")]
    assert len(windows.derive(d, sib)) == 1                                  # main: any sibling -> nothing added
    with Q.job_rules():
        assert len(windows.derive(d, sib)) == 1                              # the sibling holds Mon-Fri 4-7pm
        other = [("[3]", "21:00", "23:00")]                                  # a sibling holding something else
        ws = windows.derive(d, other)
        assert len(ws) == 2 and ws[1]["days"] == [0, 1, 2, 3, 4] and ws[1]["start_time"] == "16:00", ws
        # the summary is never read for windows (it names other branches' and neighbouring offers' windows)
        d2 = dict(d, title="Happy hour", summary="Mon-Fri 4-7pm and Sat-Sun 1-5pm at our other locations")
        assert len(windows.derive(d2)) == 1


def test_window_fixes_job_dry_run_apply_undo_and_wrong_branch_report():
    from datetime import date
    from dealfinder.atlas import window_fixes as F
    con = store.connect()
    _venue(con, "node/wf1", "WF Bar")
    con.execute("UPDATE venues SET website='https://wf.example/locations/east' WHERE venue_id='node/wf1'")
    did = _deal(con, "node/wf1", "Christmas dinner to-go, Fri Dec 25 10am-4pm", "pick up friday, december 25 $229",
                days=[4], st="10:00", en="16:00")
    night = _deal(con, "node/wf1", "Thursday happy hour all night: $3 draft", "thursday happy hour all night $3 draft",
                  days=[3], basis=("time_limited",))
    con.commit()
    tier_before = con.execute("SELECT * FROM deal_tier ORDER BY deal_id").fetchall()
    dry = F.run(con, "dates", "dry-run", today=date(2026, 11, 30))
    assert any(d["deal_id"] == did and d["action"] == "fill" for d in dry["decisions"]), dry["decisions"]
    log = str(TMP / "wf.jsonl")
    F.run(con, "dates", "apply", log=log, today=date(2026, 11, 30))
    assert tuple(con.execute("SELECT valid_from, valid_to FROM deals WHERE deal_id=?", (did,)).fetchone()) == \
        ("2026-12-25", "2026-12-25")
    assert F.run(con, "dates", "dry-run", today=date(2026, 11, 30))["fill"] == 0        # idempotent
    an = F.run(con, "all-night", "dry-run")
    assert [d["deal_id"] for d in an["decisions"] if d["action"] == "fill"] == [night], an["decisions"]
    F.run(con, "all-night", "apply", log=log)
    assert con.execute("SELECT hours_basis FROM time_window WHERE deal_id=?", (night,)).fetchone()[0] == "unstated"
    assert con.execute("SELECT * FROM deal_tier ORDER BY deal_id").fetchall() == tier_before   # no tier touched
    assert F.run(con, "dates", "undo", log=log)["undone"] == 1
    assert F.run(con, "all-night", "undo", log=log)["undone"] == 1
    assert tuple(con.execute("SELECT valid_from, valid_to FROM deals WHERE deal_id=?", (did,)).fetchone()) == (None, None)
    assert con.execute("SELECT hours_basis FROM time_window WHERE deal_id=?", (night,)).fetchone()[0] == "all_day"
    # the cited page is another host than the venue's own website -> listed
    rep = F.wrong_branch_report(con)
    assert {r["why"] for r in rep["rows"] if r["deal_id"] in (did, night)} == {"other_host"}, rep["rows"]


def test_weekday_ranges_without_a_hyphen_in_the_day_range_job():
    """(set B: P022 "mon~fri", P058 "mon · fri" stored as Monday and Friday) the range reading `jobs window-fixes
    --fix day-range` applies (discover.range_marks); ingest reads as before (its write point was removed 2026-12-08)"""
    cases = {"lunch special mon~fri | 11:00am-3:00pm": [0, 1, 2, 3, 4],
             "lunch special monday～friday 11am-3pm": [0, 1, 2, 3, 4],
             "golden hour mon · fri 4:00 pm · 6:30 pm": [0, 1, 2, 3, 4],
             "happy hour mon – fri 4-7pm": [0, 1, 2, 3, 4],
             "happy hour mon — thu 4-7pm": [0, 1, 2, 3],
             "happy hour tue thru sat 4-7pm": [1, 2, 3, 4, 5],
             "happy hour tuesday through friday 4-7pm": [1, 2, 3, 4],
             "happy hour monday to friday 4-7pm": [0, 1, 2, 3, 4]}
    off = {q: discover.days_from_text(q) for q in cases}
    assert off["lunch special mon~fri | 11:00am-3:00pm"] == [0, 4]          # ingest's reading
    for q, want in cases.items():
        assert discover.days_from_text(discover.range_marks(q)) == want, q
    # a dotted pair with no dotted clock range is a list, and three dotted days are a list
    assert discover.days_from_text(discover.range_marks("tue · thu bean & cheese pupusa $1.75 each 3-8pm")) == [1, 3]
    assert discover.days_from_text(discover.range_marks("mon · wed · fri 4:00 pm · 6:00 pm")) == [0, 2, 4]


def test_a_tilde_between_two_days_or_times_reads_as_a_hyphen():
    """"Lunch Special Mon ~ Sat, 11:30AM ~ 3:00PM" was stored Monday and Saturday: the page, the model's copy of it and
    the quotes all go through verify._fold, which now writes the range as it writes a dash."""
    from dealfinder.atlas import verify, watch
    for q, want in (("Lunch Special Mon ~ Sat, 11:30AM ~ 3:00PM", "lunch special mon - sat, 11:30am - 3:00pm"),
                    ("monday\uff5efriday 11\u301c2:30pm", "monday-friday 11-2:30pm"),
                    ("Tues. \u2053 Thurs. 4 p.m. ~ close", "tues. - thurs. 4 p.m. - close"),
                    ("Mon ~ Sat, 3:00PM ~ Closed", "mon - sat, 3:00pm - closed")):
        assert verify._fold(q) == want, (q, verify._fold(q))
        assert verify._fold(want) == want
    assert discover.days_from_text(verify._fold("Lunch Special Mon ~ Sat")) == [0, 1, 2, 3, 4, 5]
    assert any("mon - sat" in b for b in watch.normalise("<p>Lunch Special Mon ~ Sat, $24.99</p>", verdict=True))
    # "about", an ornament, a price: no range
    for q in ("open ~5:30pm", "~ monday ~ $5 tacos", "$5 ~ 12 oz draft", "monday ~ taco night"):
        assert verify._fold(q) == q, verify._fold(q)


def test_venue_facts_from_own_pages():
    """(set C) hours, temporary closures and dated closures parsed from a venue's own stored pages."""
    from datetime import date
    from dealfinder.atlas import venue_facts as F
    t0 = date(2026, 11, 30)
    cl = lambda s: [(c["date"], c["close_at"], c.get("open_at")) for c in F.closures(s, t0)]  # noqa: E731
    assert cl("happy hour 2pm-6pm closed : super bowl, thanksgiving, christmas eve, christmas ©") == \
        [("2026-12-24", None, None), ("2026-12-25", None, None)]
    assert cl("special hours thursday, dec 24, 2026 : 11am - 3pm friday, dec 25, 2026 : closed") == \
        [("2026-12-24", 900, 660), ("2026-12-25", None, None)]
    assert cl("christmas day: closed new years eve: 11am - 8pm") == [("2026-12-25", None, None)]
    assert cl("closed christmas eve: 11am - 5pm carryout only christmas day: closed") == [("2026-12-25", None, None)]
    assert cl("we will be closed thursday dec 10 for a private event") == [("2026-12-10", None, None)]
    assert cl("dec 24 closing at 3pm") == [("2026-12-24", 900, None)]
    assert cl("thursday december 3rd closed thanksgiving day!") == []           # a calendar heading, a past date
    assert cl("thursday december 3rd thirsty thursday 4pk 11:00 am - 11:00 pm") == []   # a calendar entry, no hours
    assert F.rule_hours("happy hour monday : 3pm-6pm tuesday : 3pm-6pm wednesday : 3pm-6pm") is None   # not hours
    assert F.open_at_hours("hours tues - fri @ 5pm sat @3pm sun @ 12pm")[0] == "closed"     # (set D P070)
    assert F.season("hours open may - november open 7 days a week") == [5, 6, 7, 8, 9, 10, 11]  # (set D P013)
    assert F.rule_hours("hours monday & tuesday : 5pm-9pm wednesday - saturday : 12pm-10pm sunday : closed") == \
        {0: [[1020, 1260]], 1: [[1020, 1260]], 2: [[720, 1320]], 3: [[720, 1320]], 4: [[720, 1320]],
         5: [[720, 1320]], 6: "closed"}
    assert F.temp_closed("700 plaza dr, secaucus, nj 07094 201-555-0120 temporarily closed mon - thur", "",
                         own_page=True)
    assert F.temp_closed("choose location temporarily closed houston downtown 1836 polk street, houston, tx 77003",
                         "1836 Polk St")
    assert not F.temp_closed("lake street near the hotel will be temporarily closed this weekend", "1 lake st")
    assert not F.temp_closed("our patio is temporarily closed for the season", "1 main st")
    f = F.facts({"addr": "1 Main St"}, [("https://a.example/", "hours mon closed tue-sun 4pm-10pm"),
                                        ("https://a.example/b", "hours mon 4pm - 10pm tue-sun 4pm-10pm")], t0)
    assert f["hours"]["0"] in ("ambiguous", "closed"), f


def test_set_d_row_facts():
    from datetime import date
    from dealfinder.atlas import venue_facts as F
    t0 = date(2026, 11, 30)
    # row facts from the offer's own text and the cited page around its quote
    rf = F.row_facts({"title": "Complimentary wine tasting", "summary": None},
                     ["every third thursday with nada wines 6-8pm complimentary wine tasting"], None, t0)
    assert rf["ordinal"] == "third thursday", rf
    assert F.row_facts({"title": "x"}, ["saloon sunday $10 cocktails every second and fourth sunday"], None,
                       t0)["ordinal"] == "second and fourth sunday"
    assert F.row_facts({"title": "x"}, ["yappy hour every wednesday 5-7pm, weather permitting"], None, t0)["soft"] == \
        "weather permitting"
    ex = F.row_facts({"title": "x"}, ["menu promos not available on new year's eve or valentine's day"], None, t0)
    assert ex["excluded"] == ["2026-12-31", "2027-02-14"], ex
    page = ("happy hour everyday from 4:00 - 6:00 p.m. (bar only) oysters $1 each ... hours happy hour: mon-fri 4:30 to "
            "5:30pm dining room: sun-thur 4:30 to 10pm")
    hh = F.row_facts({"title": "Happy hour food: $1 oysters", "deal_type": "happy_hour"},
                     ["happy hour everyday from 4:00 - 6:00 p.m. (bar only)"], page, t0)
    assert {"days": [0, 1, 2, 3, 4], "start": 990, "end": 1050} in hh["happy_hours"], hh


def test_daily_beside_named_days_is_read_as_before():
    """(set C P105) "daily lunch specials ... only available monday ... friday": the rule that read it as not every
    day was at the removed write point (tag parked/quote-times-write-point)."""
    quotes = ["daily lunch specials", "only available monday, tuesday, wednesday, thursday, friday"]
    win = [{"days": [0, 1, 2, 3, 4, 5, 6], "start": "11:00", "end": "15:00"}]
    wins, _ = page_set.check_windows(win, quotes)
    assert wins[0]["days"] == [0, 1, 2, 3, 4, 5, 6] or wins[0]["days"] is None      # "daily" accepted


def test_day_range_job_widens_from_the_rows_own_quote_and_undoes():
    from dealfinder.atlas import window_fixes as F
    con = store.connect()
    _venue(con, "node/dr1", "DR Sushi")
    did = _deal(con, "node/dr1", "Lunch sushi special $13, Mon & Fri 11am-3pm", "lunch special mon~fri | 11:00am-3:00pm "
                "sushi special 13.00", days=[0, 4], st="11:00", en="15:00", items=[{"name": "sushi", "price": 13}])
    lst = _deal(con, "node/dr1", "$1.75 pupusa, Tue & Thu 3-8pm", "pupusa $1.75 every tuesday & thursday, 3-8pm. || "
                "tue · thu pupusa $1.75 each 3-8pm", days=[1, 3], st="15:00", en="20:00")
    dot = _deal(con, "node/dr1", "Happy hour bites, Mon & Thu", "happy hour mon · thurs 530 · 630 bread 10", days=[0, 3])
    con.commit()
    plan = {d["deal_id"]: d for d in F.plan(con, "day-range")}
    assert plan[dot]["patch"] == {"days": [0, 1, 2, 3], "title": "Happy hour bites, Mon-Thu"}, plan[dot]
    assert plan[did]["action"] == "fill" and plan[did]["patch"] == {
        "days": [0, 1, 2, 3, 4], "title": "Lunch sushi special $13, Mon-Fri 11am-3pm"}, plan.get(did)
    assert lst not in plan or plan[lst]["action"] != "fill", plan.get(lst)
    log = str(TMP / "dr.jsonl")
    F.run(con, "day-range", "apply", log=log)
    assert json.loads(con.execute("SELECT days FROM deals WHERE deal_id=?", (did,)).fetchone()[0]) == [0, 1, 2, 3, 4]
    assert F.run(con, "day-range", "undo", log=log)["undone"] == 2
    assert json.loads(con.execute("SELECT days FROM deals WHERE deal_id=?", (did,)).fetchone()[0]) == [0, 4]


def test_day_range_job_reads_the_tilde_on_the_cited_page():
    """"Lunch special mon ~ sat ... dinner special mon ~ sat, 3:00pm ~ closed" stored "Mon & Sat", its quote naming no day:
    days, windows, title and summary are widened; a page that also writes the two days as a list is left alone."""
    from dealfinder.atlas import page_store, window_fixes as F
    con = store.connect()
    say = "Raw 2 roll special $24.99, Mon & Sat from 3pm, Sun all day"
    ids = {}
    for v, extra in (("tl1", ""), ("tl2", " taco special mon & sat")):
        _venue(con, f"node/{v}", f"Tilde {v}")
        ids[v] = _deal(con, f"node/{v}", say, "dinner special ...$24.99", days=[0, 5, 6], st="15:00")
        windows._store(con, ids[v], [{**windows.load(con, [ids[v]])[ids[v]][0], "ord": i, "days": d, "start_time": st}
                                     for i, (d, st) in enumerate((([0, 5], "15:00"), ([6], None)))])
    con.commit()
    pages = {f"https://node{v}.example/": f"dinner special mon ~ sat, 3:00pm ~ closed raw roll $24.99{x}"
             for v, x in (("tl1", ""), ("tl2", " taco special mon & sat"))}
    real, page_store.newest = page_store.newest, lambda con, url: (pages[url], store.now_iso()) if url in pages else None
    try:
        plan = {d["deal_id"]: d for d in F.plan(con, "day-range") if d["action"] == "fill"}
        log = str(TMP / "tilde.jsonl")
        before = F._state(con, ids["tl1"])
        F.run(con, "day-range", "apply", log=log)
    finally:
        page_store.newest = real
    assert ids["tl2"] not in plan and plan[ids["tl1"]]["patch"] == {
        "days": list(range(7)), "title": "Raw 2 roll special $24.99, Mon-Sat from 3pm, Sun all day"}, plan
    assert [w["days"] for w in windows.load(con, [ids["tl1"]])[ids["tl1"]]] == [[0, 1, 2, 3, 4, 5], [6]]
    row = windows._with_tags(con, [dict(con.execute("SELECT * FROM deals WHERE deal_id=?", (ids["tl1"],)).fetchone())])[0]
    assert {w["sig"] for w in windows.load(con, [ids["tl1"]])[ids["tl1"]]} == {windows.row_sig(row)}, "the windows are the row's"
    assert F.run(con, "day-range", "undo", log=log)["undone"] >= 1 and F._state(con, ids["tl1"]) == before


def test_days_a_deal_leaves_out_are_not_its_days():
    """"Happy hour 3-6pm (not Tuesdays)" was stored as a Tuesday deal, the one day it is not on."""
    from dealfinder.atlas import discover, window_fixes as F
    but = lambda *off: [d for d in range(7) if d not in off]  # noqa: E731
    for text, want in (("happy hour 3-6pm (not Tuesdays)", but(1)), ("two pizzas $30; not valid Fridays", but(4)),
                       ("$59 combo. not valid for fridays", but(4)), ("lunch 11am-3pm, not available on Saturdays", but(5)),
                       ("$7 gyoza, not Friday or Saturday", but(4, 5)), ("mon-fri 3-6pm, not wednesdays", [0, 1, 3, 4]),
                       ("Wine Not Wednesdays: half off bottles", [2]), ("why not Tuesday? half off wine", [1]),
                       ("wine-not wednesday", [2]), ("lunch $9 (not Sundays) | lunch $9, not Sundays", but(6)),
                       ("lunch 11-3 mon-sat, not holidays; not on sundays or holidays", [0, 1, 2, 3, 4, 5]),
                       ("mon-fri 2:30-5:30pm; not available thursday, december 24th", [0, 1, 2, 3, 4]),
                       ("3-5pm sunday - friday (not available holiday weekends)", [0, 1, 2, 3, 4, 6]),
                       ("oysters $2, not available thursday, december 24", None), ("$10 lunch, not valid Fri-Sun", [0, 1, 2, 3]),
                       ("sunday closed monday - friday 11-3", [0, 1, 2, 3, 4]), ("every day but Monday", but(0))):
        assert discover.days_from_text(text) == want, (text, discover.days_from_text(text))
    con = store.connect()
    _venue(con, "node/lo1", "Left Out Bar")
    rows = {k: _deal(con, "node/lo1", title, quote, days=days, st="15:00", en="18:00") for k, title, quote, days in (
        ("wrong", "Happy hour 3-6pm (not Tuesdays): $7 wine", "happy hour (not tuesdays): $7 wine", [1]),
        ("own_hours", "Bar bites $7", "happy hour 4-7pm daily except saturdays 3pm-6pm bites $7", [5]),
        ("split", "Burger and a beer $27, Mon-Fri 4-10pm and Sat-Sun from 5pm", "burger and beer $27 mon-fri", [5, 6]),
        ("right", "Wine Not Wednesdays: $5 wine", "wine not wednesdays $5 wine", [2]))}
    con.commit()
    plan = {d["deal_id"]: d for d in F.plan(con, "window-days") if d["action"] == "fill"}
    assert plan[rows["wrong"]]["patch"] == {"days": but(1)} and not {rows[k] for k in ("own_hours", "split", "right")} & set(plan), plan
    assert rows["wrong"] not in {d["deal_id"] for d in F.run(con, "window-days", "dry-run", leave_out={rows["wrong"]})["decisions"]}


def test_set_e_holiday_lists_and_hours_by_name():
    from datetime import date
    from dealfinder.atlas import venue_facts as F
    t0 = date(2026, 11, 30)
    assert F.easter(2027) == date(2027, 3, 28) and F.easter(2026) == date(2026, 4, 5) and F.easter(2030) == date(2030, 4, 21)
    assert F.broad_holiday(date(2027, 1, 18)) and F.broad_holiday(date(2027, 3, 28)) == "Easter"
    assert F.broad_holiday(date(2026, 12, 31)) and not F.broad_holiday(date(2026, 12, 8))
    days = lambda txt: [c["date"] for c in F.closures(txt, t0) if c["close_at"] is None]  # noqa: E731
    assert days("hours open daily from 11 am to 9pm closed christmas, easter, thanksgiving and bossman day sept 30th") \
        == ["2026-12-25", "2027-03-28"]
    assert days("saturday - sunday 10am-6pm (closed on thanksgiving, christmas, and new years day) contact") == \
        ["2026-12-25", "2027-01-01"]
    assert days("holiday hours we are closed on the following: new year's day easter sunday memorial day independence "
                "day labor day thanksgiving day christmas day contact") == ["2026-12-25", "2027-01-01", "2027-03-28"]
    assert days("sunday: 9:30am-9pm *closed thanksgiving and christmas day contact") == ["2026-12-25"]
    hh = {c["date"]: (c.get("open_at"), c["close_at"]) for c in F.closures(
        "2026 holiday hours: christmas eve: 11 am - 10 pm christmas day: closed new year's eve: 11 am - 11 pm new year's "
        "day: 11 am - 10 pm management", t0)}
    assert hh == {"2026-12-24": (660, 1320), "2026-12-25": (None, None), "2026-12-31": (660, 1380),
                  "2027-01-01": (660, 1320)}, hh
    assert not F.closures("new year's eve: 9pm - 2am party tickets", t0)            # no hours heading: not read
    # a venue-wide exclusion on a sibling page; not an offer's own unrelated words
    assert F.promo_excluded("menu promos not available on new year's eve or valentine's day. mondays", t0) == \
        {"2026-12-31", "2027-02-14"}
    assert not F.promo_excluded("gift cards not available on christmas day", t0)
    vf = F.facts({"addr": None}, [("https://x.example/", "hours open everyday except holidays 11am-9pm")], t0)
    assert vf["holidays_closed"] is True
    assert F.facts({"addr": None}, [("https://x.example/", "happy hour 3-6pm daily")], t0)["holidays_closed"] is False


def test_set_e_row_facts():
    from datetime import date
    from dealfinder.atlas import venue_facts as F
    t0 = date(2026, 11, 30)
    pg = ("mon-fri · 3-6pm · every week happy hour. $1 wings $5 hot dog $4 modelo happy hour may be paused on holidays, "
          "select matches, and special events. 04 keep in touch")
    assert F.row_facts({"title": "Happy hour"}, ["$1 wings $5 hot dog $4 modelo"], pg, t0)["holidays"] == \
        "holidays and special events"
    assert F.row_facts({"title": "x"}, ["happy hour available in our lounge monday - friday from 4 - 6 p.m. promotion not "
                                        "valid during holidays"], None, t0)["holidays"] == "holidays"
    rf = F.row_facts({"title": "Tastemaker Tuesdays"}, ["join us for our tastemaker tuesdays, a monthly complimentary "
                                                         "cocktail hour! 6:30 to 7:30 pm * rsvp at vip@x.com"], None, t0)
    assert rf.get("monthly") and rf["limited"].startswith("rsvp"), rf
    assert "monthly" not in F.row_facts({"title": "x"}, ["our monthly specials menu: $5 margaritas daily 3-6pm"], None, t0)
    assert F.row_facts({"title": "x"}, ["complimentary cocktails while supplies last"], None, t0)["limited"] == \
        "while supplies last"
    pr = F.row_facts({"title": "$55 Houston Restaurant Weeks menu"}, ["served daily 11:30 am - 10:00 pm available august 1"],
                     None, t0)
    assert pr["programme"] == "restaurant weeks", pr
    assert F.row_facts({"title": "x"}, ["bbq pitchers through labor day"], None, t0)["programme_end"] == "2026-09-07"
    # a page for other locations, this venue's address not beside the offer
    hq = ["happy hour monday - friday 4-6pm $5 beers"]
    v = {"addr": "13631 Saticoy St", "name": "Bludso's BBQ"}
    foot = "609 n la brea ave los angeles, ca 90036 1329 santa monica blvd los angeles, ca 90025"
    # another location's address, this one's never printed
    assert F.branch_doubt(hq[0] + " " + "x " * 300 + foot, hq, v)
    # every location in the footer, this one included: a chain-wide menu, no doubt
    assert F.branch_doubt(hq[0] + " " + "x " * 300 + foot + " 13631 saticoy st van nuys, ca 91402", hq, v) is None
    # another location's street named beside the offer, this one's not
    assert F.branch_doubt("join us at la brea: " + hq[0] + " " + "x " * 300 + foot + " 13631 saticoy st van nuys, ca 91402",
                          hq, v)
    # the venue's own branch page; a menu line is not an address
    assert F.branch_doubt(hq[0] + " " + foot, hq, {**v, "website": "https://b.example/locations/van-nuys",
                                                   "cited": "https://b.example/locations/van-nuys/menu"}) is None
    assert F.branch_doubt(hq[0] + " 16 negroni st. $12 2 eggs your way", hq, v) is None
    assert F.branch_doubt("happy hour 3-6pm $5 wine. 22 main st springfield, il 62701",
                          ["happy hour 3-6pm $5 wine"], {"addr": "22 Main St"}) is None
    assert F.branch_doubt("showing menu for grand central · dine-in happy hour monday - friday 3 pm - 7 pm sake $9",
                          ["happy hour monday - friday 3 pm - 7 pm sake $9"], {"addr": "355 W 36th St"})


def test_set_f_venue_facts():
    from datetime import date
    from dealfinder.atlas import venue_facts as F
    t0 = date(2026, 11, 30)
    assert F.row_facts({"title": "x"}, ["happy hour 50% off beer and wine bushfire rewards members only 2pm - 5pm"],
                       None, t0)["limited"] == "rewards members only"
    # closed for repairs; abbreviated day ranges; a single-day override; several branches, no address
    assert F.temp_closed("1205 half street se washington dc 20003 p (202) 555-0120 hours we are closed for repairs and "
                         "hope to reopen soon.", "1205 Half Street SE")
    ab = F.abbrev_hours("hours m-t | closed w-th | 4pm-12am f | 4pm-2am sat | 11am-2am sun | 11am-9pm location")
    assert ab[0] == ab[1] == "closed" and ab[2] == [[960, 1440]] and ab[5] == [[660, 1560]], ab
    ph = F.page_hours("hours sunday- thursday: 11 am - 11 pm friday & saturday: 11 am - 1 am monday: 6-11pm contact", None)
    assert ph[0] == [[1080, 1380]] and ph[1] == [[660, 1380]], ph
    two = ("woodland hills hours mon - sun 11:30 am - 2:45 pm, 5:30 pm - 9:00 pm order online canoga park hours mon - sun "
           "11:15 am - 2:45 pm, 5:15 pm - 9:30 pm order online")
    bh = F.branch_hours(two)
    assert bh[0] == [[690, 885], [1050, 1260]], bh
    assert F.facts({"addr": None}, [("https://x.example/", two)], t0)["hours"]["0"] == [[690, 885], [1050, 1260]]
    assert F.unlisted_location({"addr": "8058 N Oracle Rd"}, [("u", "tucson location 3010 w. valencia rd. tucson, az "
                                                                   "85746 520-555-0120")])
    assert F.unlisted_location({"addr": "3010 W Valencia Rd"}, [("u", "tucson location 3010 w. valencia rd. tucson, az "
                                                                     "85746")]) is None
    assert F.unlisted_location({"addr": "8058 N Oracle Rd"}, [("u", "menu 3010 w. valencia rd. tucson, az 85746")]) is None


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    for fn in fns:
        fn()
        print("ok", fn.__name__)
    print(f"all {len(fns)} quote-times tests passed")
