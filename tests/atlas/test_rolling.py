"""Offline tests for the rolling day-by-day specials parser (atlas/rolling.py, `jobs rolling-rebuild`, the refresh's
hand-off in refresh._page / refresh._run; docs/DECISIONS.md 2026-11-27 "Rolling specials parser").

Fixture pages are invented (venues, offers and prices made up); every date is fixed (the read date is passed in, and
the refresh's local date is patched), so no test depends on the day it runs. No network (sockets refused; refresh
pages through an httpx MockTransport), no LLM (the entry reader is faked). Own temporary DB.

    .venv/bin/python tests/atlas/test_rolling.py
"""
import _nomodel  # noqa: F401  (review of #81) first: no test reaches a model (tests/atlas/_nomodel.py)
import json
import os
import sys
import tempfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TMP = Path(tempfile.mkdtemp(prefix="atlas_rolling_"))
os.environ["DEALFINDER_ATLAS_DB"] = str(TMP / "atlas0.db")
os.environ["ATLAS_REST_FILE"] = str(TMP / "rests.json")
os.environ["ATLAS_OSM_EXTRACT"] = "0"
os.environ["ATLAS_MORNING_LOCK"] = str(TMP / "morning.lock")
os.environ.pop("DEALFINDER_PUBLIC", None)
os.environ.pop("ATLAS_ROLLING_PARSER", None)
os.environ["ATLAS_ROW_CHECK"] = "0"   # (2026-12-10) the row check is on by default; its own tests are test_row_check.py
sys.path.insert(0, str(ROOT))

import socket  # noqa: E402


def _no_socket(*a, **k):
    raise OSError("no network in tests")


socket.create_connection = _no_socket

from dealfinder import livefetch as lf  # noqa: E402
from dealfinder.atlas import discover, refresh, rolling, store, watch  # noqa: E402
from dealfinder.atlas import venues as _venues  # noqa: E402

_venues._nominatim = _no_socket

FRI = date(2031, 3, 7)            # a Friday: the fixtures' first read
_WD = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
_MO = ("january", "february", "march", "april", "may", "june", "july", "august", "september", "october", "november",
       "december")


def head(d: date) -> str:
    sfx = "th" if 11 <= d.day <= 13 else {1: "st", 2: "nd", 3: "rd"}.get(d.day % 10, "th")
    return f"{_WD[d.weekday()]} {_MO[d.month - 1]} {d.day}{sfx}"


def week(start: date, entries_of, n: int = 7, repeat_head: bool = False) -> str:
    """A vendor page: chrome, then each of n days from start with its entries (entries_of(date) -> [str]), then a
    footer."""
    out = ["the copper kettle - specials skip to main content menu drinks specials events order specials"]
    for i in range(n):
        d = start + timedelta(days=i)
        es = entries_of(d) or []
        if not es:
            continue
        if repeat_head:
            out += [f"{head(d)} {e}" for e in es]
        else:
            out.append(head(d) + " " + " ".join(es))
    out.append("book a party , opens in a new tab")
    return " ".join(out)


CANS = "$5 16oz copper cans 11:00 am - 02:00 am"
PINTS_SUN = "$4 pints of kettle lager 12:00 pm - 11:00 pm"
PINTS = "$4 pints of kettle lager 11:00 am - 02:00 am"
TACO = "taco tuesday $2 tacos 04:00 pm - 09:00 pm"
SANDWICH = "$8 chicken sandwich 11 am - 2 pm & 10 pm - 1am *add-ons extra* 11:00 am - 02:00 pm"
SAND_TEXT = "$8 chicken sandwich 11 am - 2 pm & 10 pm - 1am *add-ons extra"      # the entry as parsed (edges trimmed)


def standard(d):
    es = []
    if d.weekday() in (4, 5):
        es.append(CANS)
    if d.weekday() == 6:
        es.append(PINTS_SUN)
    elif d.weekday() in (2, 4):
        es.append(PINTS)
    if d.weekday() == 1:
        es.append(TACO)
    if d.weekday() < 5:
        es.append(SANDWICH)
    return es


# ---------------------------------------------------------------------------------------------- parse
def test_parse_splits_by_heading_and_by_clock_range():
    p = rolling.parse(week(FRI, standard), FRI)
    assert rolling.fits(p), p["misfits"]
    assert p["view"] == (FRI, FRI + timedelta(days=6)), p["view"]
    fri = p["dates"][0]
    assert fri["date"] == FRI and [e["text"] for e in fri["entries"]] == [
        "$5 16oz copper cans", "$4 pints of kettle lager", SAND_TEXT], fri
    assert fri["entries"][0]["window"] == ("11:00", "02:00")
    assert p["footer"].startswith("book a party")


def test_parse_reads_a_heading_before_every_entry_and_image_placeholders():
    page = week(FRI, standard, repeat_head=True).replace("$5 16oz copper cans", "special image 2 $5 16oz copper cans")
    p = rolling.parse(page, FRI)
    assert rolling.fits(p), p["misfits"]
    assert sum(len(d["entries"]) for d in p["dates"]) == sum(len(standard(FRI + timedelta(days=i))) for i in range(7))
    assert p["dates"][0]["entries"][0]["text"] == "$5 16oz copper cans"


def test_parse_reads_a_start_only_clock_and_stops_at_the_footer():
    page = week(FRI, lambda d: ["$12 carafe of sangria - dinner only 04:00 pm -"] if d.weekday() == 4 else
                ["$6 well drinks 11:00 am - 01:00 am"])
    page = page.replace("book a party", "location the copper kettle 100 main st springfield, zz 99999 get directions "
                        "mon-thu 11:00 am - 09:00 pm book a party")
    p = rolling.parse(page, FRI)
    assert rolling.fits(p), p["misfits"]
    assert p["dates"][0]["entries"][0]["window"] == ("16:00", None)
    assert [e["text"] for e in p["dates"][-1]["entries"]] == ["$6 well drinks"], p["dates"][-1]


def test_pages_that_do_not_fit():
    # a stale page: last year's dates, whose weekdays are wrong for this year
    stale = week(date(2030, 3, 7), standard)
    assert not rolling.fits(rolling.parse(stale, FRI))
    # an events calendar: dated headings weeks away, no clock ranges
    ev = "events friday april 18th trivia night with prizes saturday may 3rd live band on the patio"
    assert not rolling.fits(rolling.parse(ev, FRI))
    # words between two headings that no clock range closes
    loose = week(FRI, standard).replace(head(FRI + timedelta(days=1)), "we are closed for a private party " +
                                        head(FRI + timedelta(days=1)))
    p = rolling.parse(loose, FRI)
    assert not rolling.fits(p) and "no clock range" in p["misfits"][0], p["misfits"]
    assert rolling.parse("no dated headings here 11:00 am - 02:00 pm", FRI) is None


def test_a_dated_phrase_inside_an_entry_is_not_a_heading():
    page = week(FRI, lambda d: ["winner special! starts thursday june 11th! $26 combo 11:00 am - 10:00 pm"])
    p = rolling.parse(page, FRI)
    assert rolling.fits(p), p["misfits"]
    assert len(p["dates"]) == 7 and "thursday june 11th" in p["dates"][0]["entries"][0]["text"]


def test_body_windows():
    assert rolling.body_windows("$8 sandwich 11 am - 2 pm & 10 pm - 1am", ("11:00", "14:00")) == \
        [("11:00", "14:00"), ("22:00", "01:00")]
    assert rolling.body_windows("bar happy hour 2:00 pm - 6:00 pm & 9:00 pm - close", ("14:00", "18:00")) == \
        [("14:00", "18:00"), ("21:00", None)]
    # a day's entry printed over the day's hours: the entry's own window inside it
    assert rolling.body_windows("burgers till sold out! happy hour 11 am - 5 pm", ("11:00", "00:00")) == \
        [("11:00", "17:00")]
    # "4-6" (no meridiem) is left to the vendor's range; a range outside it too
    assert rolling.body_windows("happy hour 4-6", ("16:00", "18:00")) == [("16:00", "18:00")]
    assert rolling.body_windows("brunch 9 am - 1 pm", ("16:00", "18:00")) == [("16:00", "18:00")]


# ---------------------------------------------------------------------------------------------- group / rows
def test_group_gives_each_entry_its_own_days_and_each_day_its_own_hours():
    st = rolling.accumulate(None, rolling.parse(week(FRI, standard), FRI), FRI)
    by = {s["text"]: s for s in st.values()}
    pints = rolling.rows_of(by["$4 pints of kettle lager"], FRI)
    # Wed and Fri 11am-2am, Sunday 12-11pm: two rows, never one window copied to the other days
    assert [(r["days"], r["start_time"], r["end_time"]) for r in pints] == [([2, 4], "11:00", "02:00"),
                                                                            ([6], "12:00", "23:00")], pints
    cans = rolling.rows_of(by["$5 16oz copper cans"], FRI)
    assert [(r["days"], r["start_time"]) for r in cans] == [([4, 5], "11:00")]
    sand = rolling.rows_of(by[SAND_TEXT], FRI)
    assert [(r["days"], r["start_time"], r["end_time"]) for r in sand] == [([0, 1, 2, 3, 4], "11:00", "14:00"),
                                                                           ([0, 1, 2, 3, 4], "22:00", "01:00")]
    taco = rolling.rows_of(by["taco tuesday $2 tacos"], FRI)
    assert taco == [{"days": [1], "start_time": "16:00", "end_time": "21:00", "valid_from": None, "valid_to": None}]


def test_titles_are_written_from_the_rows_own_fields():
    st = rolling.accumulate(None, rolling.parse(week(FRI, standard), FRI), FRI)
    s = next(x for x in st.values() if x["text"].startswith("$8 chicken"))
    rows = rolling.rows_of(s, FRI)
    titles = [rolling.title_of(rolling.label_of(s["text"], None), r) for r in rows]
    assert titles == ["$8 chicken sandwich, Mon-Fri 11am-2pm", "$8 chicken sandwich, Mon-Fri 10pm-1am"], titles
    # the model's label when its prices are the entry's; never one that prints another price
    assert rolling.label_of("$4 pints of kettle lager", {"label": "$4 Kettle Lager pints"}) == "$4 Kettle Lager pints"
    assert rolling.label_of("$4 pints of kettle lager", {"label": "$3 Kettle Lager pints"}) == "$4 pints of kettle lager"
    assert rolling.days_text([0, 2, 4]) == "Mon, Wed & Fri" and rolling.days_text([1, 3]) == "Tue & Thu"
    assert rolling.days_text([0, 1, 3, 4]) == "Mon, Tue, Thu & Fri" and rolling.days_text([0, 1, 2, 4]) == "Mon-Wed & Fri"
    assert rolling.label_of("$2 off drafts until 3pm - 6pm", None) == "$2 off drafts"
    # a title cut at its length never leaves "$1" out of "$1 off"
    long = "kettle apps $8 all day every sunday and $1 off soups when ordered"
    assert [rolling._cut(long, n) for n in (42, 45)] == ["kettle apps $8 all day every sunday"] * 2
    assert rolling._cut(long, 47).endswith("and $1 off")
    assert rolling.days_text(None) == "daily" and rolling.window_text("16:00", None) == "from 4pm"
    # day words in the entry that the row's days contradict leave the title; a named day special that agrees stays
    fri = {"days": [4], "start_time": "16:00", "end_time": "19:00"}
    assert rolling.title_of("Any two tacos for $10 monday through friday", fri) == "Any two tacos for $10, Fri 4-7pm"
    assert rolling.title_of("Fish fry friday $14", fri) == "Fish fry friday $14, Fri 4-7pm"
    assert rolling.title_of("$4 pints of monday night lager", fri) == "$4 pints of monday night lager, Fri 4-7pm"
    assert rolling.title_of("Daily happy hour $6 wells", dict(fri, days=[0, 1, 2, 3, 4])) == \
        "Happy hour $6 wells, Mon-Fri 4-7pm"
    one = {"days": [5], "start_time": "18:00", "end_time": "22:00", "valid_from": "2031-03-08", "valid_to": "2031-03-08"}
    assert rolling.title_of("Anniversary party $5 drafts", one) == "Anniversary party $5 drafts, Sat Mar 8 6-10pm"


def test_a_one_off_listed_on_one_date_gets_that_date():
    page = week(FRI, lambda d: (["season finale watch party $5 drafts 06:00 pm - 10:00 pm"] if d.weekday() == 5 else [])
                + standard(d))
    st = rolling.accumulate(None, rolling.parse(page, FRI), FRI)
    s = next(x for x in st.values() if "watch party" in x["text"])
    assert rolling.rows_of(s, FRI) == [{"days": [5], "start_time": "18:00", "end_time": "22:00",
                                        "valid_from": "2031-03-08", "valid_to": "2031-03-08"}]
    # its own recurrence words keep a listing weekly; a fraction is no date; a footnote's "special events" is no event
    assert not rolling.one_off("tailgate thursdays $3 domestics")
    assert not rolling.one_off("buy 5 get 5 free wings! 1/2 off boneless wings")
    assert not rolling.one_off("happy hour! $1 off drafts *no specials on gamedays or special events")
    assert rolling.one_off("thursday 3/13 only: $10 bottles") and rolling.one_off("st. patrick's party $4 green beer")


def test_accumulate_across_mornings():
    # morning 1 (Friday): a full week
    st = rolling.accumulate(None, rolling.parse(week(FRI, standard), FRI), FRI)
    k_taco = next(k for k, s in st.items() if s["text"].startswith("taco tuesday"))
    k_cans = next(k for k, s in st.items() if s["text"].startswith("$5 16oz"))
    # morning 2 (Saturday): the list now shows Saturday to Tuesday only (a shorter view): Wednesday-Friday are not in
    # view, so Friday's cans stay; Tuesday is in view without the taco special, so it ends
    sat = FRI + timedelta(days=1)
    page = week(sat, lambda d: [e for e in standard(d) if e != TACO], n=4)
    st2 = rolling.accumulate(st, rolling.parse(page, sat), sat)
    assert st2[k_taco]["ended"] == sat.isoformat() and rolling.rows_of(st2[k_taco], sat) == []
    assert sorted(st2[k_cans]["days"]) == ["4", "5"], st2[k_cans]["days"]
    # morning 3 (the next Friday): Friday comes round in view without the cans; Saturday still lists them
    fri2 = FRI + timedelta(days=7)
    page = week(fri2, lambda d: [e for e in standard(d) if not (e == CANS and d.weekday() == 4)])
    st3 = rolling.accumulate(st2, rolling.parse(page, fri2), fri2)
    assert sorted(st3[k_cans]["days"]) == ["5"] and not st3[k_cans]["ended"]
    # and the taco special listed again is live again
    assert not st3[k_taco]["ended"] and list(st3[k_taco]["days"]) == ["1"]


def test_a_home_page_today_block_is_one_days_evidence():
    home = ("the copper kettle home about specials $6 margaritas 03:00 pm - 06:00 pm $1 off drafts 03:00 pm - 06:00 pm "
            "all specials our story")
    p = rolling.parse_today(home, FRI)
    assert rolling.fits(p) and p["view"] == (FRI, FRI) and len(p["dates"][0]["entries"]) == 2, p
    st = rolling.accumulate(None, p, FRI)
    assert all(list(s["days"]) == ["4"] for s in st.values())
    assert rolling.parse_today("no specials block here", FRI) is None


def test_match_rows_prefers_the_entry_whose_words_are_the_quote():
    st = rolling.accumulate(None, rolling.parse(week(FRI, lambda d: [
        "$8 rye cocktails 11:00 am - 02:00 am", "$8 gin cocktails / $8 rye cocktails 12:00 pm - 11:00 pm"]), FRI), FRI)
    rows = [{"deal_id": "a"}, {"deal_id": "b"}]
    q = {"a": ["sunday march 9th $8 gin cocktails / $8 rye cocktails 12:00 pm - 11:00 pm"], "b": ["$8 rye cocktails"]}
    m = rolling.match_rows(st, rows, q)
    texts = {i: st[k]["text"] for k, ids in m.items() for i in ids}
    assert texts == {"a": "$8 gin cocktails / $8 rye cocktails", "b": "$8 rye cocktails"}, texts


# ---------------------------------------------------------------------------------------------- review of #78
def test_an_entry_whose_clock_is_unclear_is_held_not_guessed():
    v = ("16:00", "18:00")
    assert rolling.clock_unclear("happy hour 4-6", v, [v]) is None            # one reading is the list's range
    assert rolling.clock_unclear("happy hour 4:00-6:00 in the bar", v, [v]) is None
    assert rolling.clock_unclear("$5-7 wings and 2-4 people per table", v, [v]) is None   # a price, a party size
    late = ("17:00", "02:00")
    assert rolling.clock_unclear("happy hour 5-7 karaoke @ 8pm", late, [late])       # 5-7 is not 5pm-2am
    rew = ("21:00", "01:30")
    assert rolling.clock_unclear("wednesday rewind - $3 rails | $3 stouts | 7pm-close", rew,
                                 rolling.body_windows("wednesday rewind - $3 rails | $3 stouts | 7pm-close", rew))
    page = week(FRI, lambda d: ["happy hour 5-7 $4 wells 05:00 pm - 02:00 am"] + standard(d))
    st = rolling.accumulate(None, rolling.parse(page, FRI), FRI)
    k = next(k for k, s in st.items() if "wells" in s["text"])
    work = {"state": st, "read": FRI, "site": "kettle.test"}
    pl = rolling.plan(work, {k: {"kind": "offer"}}, ["node/7"], set())
    assert pl["unclear"] == [k] and not pl["rows"], pl


def test_a_notice_is_never_an_offer_and_terms_decide_seeding():
    assert rolling.notice("postponed: trivia night & $1 off drafts") and rolling.notice("we are closed for the holiday")
    assert not rolling.notice("burnt ends till sold out! happy hour 11 am - 5 pm")
    assert not rolling.offer_terms("join us for happy hour!") and not rolling.offer_terms("happy hour 4-6pm")
    assert rolling.offer_terms("$1 off drafts") and rolling.offer_terms("half price apps")
    assert rolling.offer_terms("buy one get one tacos") and rolling.offer_terms("20% off bottles")
    page = week(FRI, lambda d: ["postponed - $3 lager night 06:00 pm - 10:00 pm"] if d.weekday() == 0 else standard(d))
    st = rolling.accumulate(None, rolling.parse(page, FRI), FRI)
    cls = {k: {"kind": "offer"} for k in st}
    pl = rolling.plan({"state": st, "read": FRI, "site": "kettle.test"}, cls, ["node/7"], set())
    k = next(k for k, s in st.items() if "postponed" in s["text"])
    assert k in pl["not_offer"] and all(kk != k for _o, kk, _r, _i in pl["rows"]), pl


HH = {0: "cocktail happy hour 'til 6pm. $2 off select cocktails like the copper mule & the kettle spritz",
      1: "cocktail happy hour 'til 6pm. $2 off select cocktails like the copper mule and many more!",
      2: "happy hour 'til 6pm! take $2 off select cocktails",
      3: "cocktail happy hour 'til 6pm. $2 off select cocktails!",
      4: "cocktail happy hour 'til 6pm. $2 off select cocktails like the copper mule, kettle spritz & margaritas!"}


def test_one_offer_worded_differently_each_day_is_one_family():
    def ents(d):
        if d.weekday() > 4:
            return ["$5 burgers 11:00 am - 10:00 pm"] if d.weekday() == 5 else ["$5 tacos 11:00 am - 10:00 pm"]
        return [HH[d.weekday()] + (" 12:00 pm - 06:00 pm" if d.weekday() == 4 else " 03:00 pm - 06:00 pm")]
    st = rolling.accumulate(None, rolling.parse(week(FRI, ents), FRI), FRI)
    cls = {k: {"kind": "offer", "deal_type": "happy_hour" if "happy" in s["text"] else "price_point"}
           for k, s in st.items()}
    fstate, fcls, members = rolling.families(st, cls)
    fam = [ks for ks in members.values() if len(ks) > 1]
    assert len(fam) == 1 and len(fam[0]) == 5, members
    fk = rolling.families(st, cls)[2]
    work = {"state": st, "fstate": fstate, "read": FRI, "site": "kettle.test"}
    rows = rolling.plan(work, fcls, ["node/7"], set())["rows"]
    hh = sorted((r["days"], r["start_time"], r["end_time"]) for _o, k, r, _i in rows if len(fk.get(k, [])) == 5)
    assert hh == [([0, 1, 2, 3], "15:00", "18:00"), ([4], "12:00", "18:00")], hh
    # its words are the shortest wording's (true on every day); $5 burgers and $5 tacos (two offers) stay apart
    assert fstate[next(k for k, ks in members.items() if len(ks) == 5)]["text"] == HH[2]
    assert sum(1 for ks in members.values() if len(ks) == 1) == 2
    # two wordings listed on the same weekday are two offers, never one family
    st2 = rolling.accumulate(None, rolling.parse(week(FRI, lambda d: [HH[0] + " 03:00 pm - 06:00 pm",
                                                                      HH[1] + " 03:00 pm - 06:00 pm"]), FRI), FRI)
    assert all(len(ks) == 1 for ks in rolling.families(st2, {})[2].values())


def test_ten_mornings_accumulate_and_end():
    """Twelve mornings over Thanksgiving week 2031 (Thursday November 27), Wednesday Nov 19 to Sunday Nov 30: the list
    shows the coming 7 days each morning (4 on the fifth)."""
    start = date(2031, 11, 19)
    assert start.weekday() == 2 and rolling.holiday(date(2031, 11, 27)) and not rolling.holiday(date(2031, 11, 20))
    DRAFTS = "$3 thursday drafts 04:00 pm - 08:00 pm"            # weekly Thursday; the venue shuts on Thanksgiving
    LAGER = "$4 copper lager pints 11:00 am - 11:00 pm"          # weekly Thursday; dropped by the venue from Dec 4
    CANS2 = "$5 16oz copper cans 11:00 am - 02:00 am"            # weekly Friday / Saturday
    PARTY = "season finale watch party $5 drafts 06:00 pm - 10:00 pm"     # one-off, Saturday Nov 29 only

    def entries(d):
        if d == date(2031, 11, 27):
            return ["closed for thanksgiving - happy holidays! 12:00 pm - 01:00 pm"]
        es = ["$2 drip coffee 08:00 am - 11:00 am"]                  # every other day
        if d.weekday() == 3:
            es.append(DRAFTS)
            if d < date(2031, 12, 4):
                es.append(LAGER)
        if d.weekday() in (4, 5):
            es.append(CANS2)
        if d == date(2031, 11, 29):
            es.append(PARTY)
        return es
    st, log = None, {}
    for i in range(12):
        read = start + timedelta(days=i)
        # the fifth morning (Sunday Nov 23) the page shows 4 days only, Sunday to Wednesday: Friday / Saturday not shown
        st = rolling.accumulate(st, rolling.parse(week(read, entries, n=4 if i == 4 else 7), read), read)
        log[read] = {s["text"][:12]: (sorted(s["days"]), s.get("ended"), rolling.rows_of(s, read)) for s in st.values()}
    days = [start + timedelta(days=i) for i in range(12)]

    def by(d, t):
        return log[d][t]
    # the cans: out of view on the fifth morning, kept; Friday / Saturday throughout
    assert all(by(d, "$5 16oz copp")[0] == ["4", "5"] and not by(d, "$5 16oz copp")[1] for d in days)
    # the Thursday drafts: Thanksgiving (only a closure notice under it, a public holiday) is no evidence, so the
    # offer stays Thursday through the week and after it
    bad = [(d, by(d, "$3 thursday ")) for d in days if by(d, "$3 thursday ")[0] != ["3"] or by(d, "$3 thursday ")[1]]
    assert not bad, bad
    # the lager: missed on Thanksgiving (kept), then Thursday Dec 4, a normal day, comes into view without it on
    # Friday Nov 28's read: ended then, no row
    assert by(date(2031, 11, 27), "$4 copper la")[0] == ["3"] and not by(date(2031, 11, 27), "$4 copper la")[1]
    assert by(date(2031, 11, 28), "$4 copper la")[1] == "2031-11-28" and by(date(2031, 11, 28), "$4 copper la")[2] == []
    # the watch party: a row dated Saturday Nov 29 only (never weekly) while it is in view; ended when its weekday
    # comes round without it (Saturday Dec 6 enters the view on Sunday Nov 30's read)
    assert by(date(2031, 11, 24), "season final")[2] == [{"days": [5], "start_time": "18:00", "end_time": "22:00",
                                                         "valid_from": "2031-11-29", "valid_to": "2031-11-29"}]
    assert by(date(2031, 11, 29), "season final")[2][0]["valid_to"] == "2031-11-29"
    assert by(date(2031, 11, 30), "season final")[1] == "2031-11-30"
    # the closure notice itself is never an offer
    assert rolling.notice(next(s["text"] for s in st.values() if s["text"].startswith("closed")))


def test_a_missing_heading_drops_a_weekday_only_the_second_time():
    fri = date(2031, 3, 7)
    WINGS = "$1 wings 05:00 pm - 09:00 pm"

    def ents(skip):
        def f(d):
            if d in skip:
                return []
            return ["$2 coffee 08:00 am - 11:00 am"] + ([WINGS] if d.weekday() == 0 else [])
        return f
    st = rolling.accumulate(None, rolling.parse(week(fri, ents(set())), fri), fri)
    k = next(k for k, s in st.items() if "wings" in s["text"])
    # the next Monday's heading is missing (nothing printed under it): kept
    r2 = fri + timedelta(days=7)            # (the missing Monday mid-view: a view ends at its last heading)
    st = rolling.accumulate(st, rolling.parse(week(r2, ents({date(2031, 3, 17)})), r2), r2)
    assert st[k]["days"].get("0") and not st[k]["ended"], st[k]
    # and the Monday after: the second such date ends it
    r3 = fri + timedelta(days=14)
    st = rolling.accumulate(st, rolling.parse(week(r3, ents({date(2031, 3, 17), date(2031, 3, 24)})), r3), r3)
    assert st[k]["ended"] == r3.isoformat(), st[k]


# ---------------------------------------------------------------------------------------------- store
CALLS: list = []


def fake_classify(venue, entries):
    CALLS.append([t for _k, t in entries])
    out = {}
    for k, t in entries:
        if "trivia" in t:
            out[k] = {"kind": "event", "deal_type": "special", "items": [], "categories": [], "label": None}
        else:
            price = float(t.split("$")[1].split()[0]) if "$" in t else None
            out[k] = {"kind": "offer", "deal_type": "price_point", "items": [{"name": t[:40], "price": price,
                                                                              "regular_price": None}],
                      "categories": ["drinks"], "label": None}
    return out, {"cost_usd": 0.001}


_n = [0]
URL = "https://kettle.test/specials"


def fresh_db():
    _n[0] += 1
    store.DB = TMP / f"atlas{_n[0]}.db"
    lf.CACHE.clear()
    lf.CACHE.robots.clear()
    lf._REST.clear()
    con = store.connect()
    con.execute("INSERT INTO venues (venue_id, name, norm_name, amenity, lat, lon, cell, website, addr, source) VALUES "
                "('node/7', 'The Copper Kettle', 'copper kettle', 'bar', 40.7845, -73.9775, ?, 'https://kettle.test/',"
                " '100 Main St', 'osm')", (store.cell_of(40.7845, -73.9775),))
    con.commit()
    CALLS.clear()
    return con


def legacy(con, did, title, days, start, end, quote, items=None):
    """A row the model-based path stored earlier (its days wrong on purpose)."""
    con.execute("INSERT INTO deals (deal_id, scope, venue_id, title, items, deal_type, days, start_time, end_time, trust, "
                "status, first_seen, last_checked, last_confirmed) VALUES (?, 'venue', 'node/7', ?, ?, 'price_point', ?, "
                "?, ?, 'confirmed', 'active', '2031-03-01', '2031-03-01', '2031-03-01')",
                (did, title, json.dumps(items or []), json.dumps(days) if days else None, start, end))
    con.execute("INSERT INTO evidence (deal_id, url, host, kind, quote, page_confirmed, checked_at) VALUES "
                "(?, ?, 'kettle.test', 'venue_site', ?, 1, '2031-03-01')", (did, URL, quote))
    con.execute("INSERT INTO deal_refresh (deal_id, url, linked_at) VALUES (?, ?, '2031-03-01')", (did, URL))
    con.commit()


def page_html(text):
    return f"<html><body><main><p>{text}</p></main></body></html>"


def test_write_page_replaces_the_old_rows_with_the_parsers():
    con = fresh_db()
    legacy(con, "old_pints", "$4 pints of kettle lager, every day 12-11pm", None, "12:00", "23:00",
           "sunday march 9th $4 pints of kettle lager 12:00 pm - 11:00 pm", [{"name": "kettle lager pint", "price": 4}])
    legacy(con, "old_gone", "$9 burger, Friday", [4], None, None, "$9 smash burger with fries")
    text = week(FRI, standard)
    lf.CACHE.put(lf.Page(URL, 200, URL, page_html(text), datetime.now().timestamp(), 0.0, content_type="text/html"))
    work = rolling.read_page(con, URL, text, FRI, "node/7")
    assert work["fits"] and work["skip"] == {"old_pints", "old_gone"}, work.get("skip")
    dry = rolling.write_page(con, work, dry_run=True)
    assert con.execute("SELECT COUNT(*) FROM deals WHERE deal_id LIKE 'r%'").fetchone()[0] == 0, "a dry run writes"
    # (no reading yet for three entries: the unmatched old row waits; so does the matched one, whose "every day"
    # reaches past its entry's Wed / Fri / Sun while other entries wait: review of #78)
    assert dry["seeded"] == 1 and dry["waiting"] == 3 and dry["replaced"] == 0 and dry["kept_uncovered"] == 1, dry
    res = rolling.write_page(con, work, page_raw=page_html(text), classify_fn=fake_classify)
    con.commit()
    assert len(CALLS) == 1 and len(CALLS[0]) == 3, CALLS      # one call, the three entries no stored row quotes
    assert res["replaced"] == 2 and res["stored"] == res["rows"] == 6, res
    got = {(r["title"], r["days"], r["start_time"], r["end_time"]) for r in con.execute(
        "SELECT title, days, start_time, end_time FROM deals WHERE status='active' AND deal_id LIKE 'r%'")}
    assert ("$4 pints of kettle lager, Wed & Fri 11am-2am", "[2, 4]", "11:00", "02:00") in got, got
    assert ("$4 pints of kettle lager, Sun 12-11pm", "[6]", "12:00", "23:00") in got, got
    assert ("Taco tuesday $2 tacos, Tue 4-9pm", "[1]", "16:00", "21:00") in got, got
    st = {r[0]: r[1] for r in con.execute("SELECT deal_id, status FROM deals WHERE deal_id LIKE 'old_%'")}
    assert st == {"old_pints": "expired", "old_gone": "expired"}, st
    ch = con.execute("SELECT new_deal_id, status FROM deal_change WHERE old_deal_id='old_pints' AND status='replaced'"
                     ).fetchone()
    assert ch and ch[0].startswith("r"), ch
    # the next morning (Saturday): nothing new to read, no call; the rows carry their ids
    CALLS.clear()
    sat = FRI + timedelta(days=1)
    text2 = week(sat, standard)
    w2 = rolling.read_page(con, URL, text2, sat, "node/7")
    assert w2["owned"] == set(res["stored_ids"]) and not w2["legacy"], w2["legacy"]
    r2 = rolling.write_page(con, w2, page_raw=page_html(text2), classify_fn=fake_classify)
    con.commit()
    assert CALLS == [] and r2["retired_own"] == 0 and set(r2["stored_ids"]) == set(res["stored_ids"]), r2


def test_an_owner_decision_is_never_touched_and_holds_for_the_parsers_row():
    con = fresh_db()
    legacy(con, "held", "$5 cans every day", None, "11:00", "02:00", "$5 16oz copper cans",
           [{"name": "copper can", "price": 5}])
    con.execute("INSERT INTO deal_override (at, deal_id, venue_id, status, reason, by, url, quote) VALUES "
                "('2031-03-02', 'held', 'node/7', 'unserved', 'terms wrong', 'owner', ?, '$5 16oz copper cans')", (URL,))
    # (review of #78) a served row of the same entry: not retired for parser rows that start unserved
    legacy(con, "served", "$5 copper cans Fri-Sat", [4, 5], "11:00", "02:00", "$5 16oz copper cans",
           [{"name": "copper can", "price": 5}])
    con.commit()
    text = week(FRI, standard)
    work = rolling.read_page(con, URL, text, FRI, "node/7")
    res = rolling.write_page(con, work, page_raw=page_html(text), classify_fn=fake_classify)
    con.commit()
    # (2026-11-29, overrides.INHERIT_SAME_TERMS_ONLY) the owner held the EVERY-DAY row for wrong terms; the parser's row
    # of the entry states other terms (Fri & Sat), so the hold is not passed to it: it is served and takes the place of
    # the served Fri-Sat row of the same terms. The held row itself is never touched
    assert res["kept_override"] == 1 and not res.get("kept_held"), res
    assert con.execute("SELECT status FROM deals WHERE deal_id='held'").fetchone()[0] == "active"
    new = [r[0] for r in con.execute("SELECT deal_id FROM deals WHERE deal_id LIKE 'r%' AND title LIKE '$5 16oz%'")]
    assert new and not any(con.execute("SELECT 1 FROM deal_override WHERE deal_id=?", (i,)).fetchone()
                           for i in new), new
    assert con.execute("SELECT status FROM deal_override WHERE deal_id='held'").fetchone()[0] == "unserved"
    # a parser row with the SAME terms as the held row still inherits its hold
    con2 = fresh_db()
    legacy(con2, "held", "$5 cans Fri-Sat", [4, 5], "11:00", "02:00", "$5 16oz copper cans",
           [{"name": "copper can", "price": 5}])
    con2.execute("INSERT INTO deal_override (at, deal_id, venue_id, status, reason, by, url, quote) VALUES "
                 "('2031-03-02', 'held', 'node/7', 'unserved', 'not served', 'owner', ?, '$5 16oz copper cans')", (URL,))
    con2.commit()
    work = rolling.read_page(con2, URL, text, FRI, "node/7")
    rolling.write_page(con2, work, page_raw=page_html(text), classify_fn=fake_classify)
    con2.commit()
    new = [r[0] for r in con2.execute("SELECT deal_id FROM deals WHERE deal_id LIKE 'r%' AND title LIKE '$5 16oz%'")]
    assert new and all(con2.execute("SELECT 1 FROM deal_override WHERE deal_id=? AND status='unserved'", (i,)).fetchone()
                       for i in new), new


def test_review78_store_rules():
    """(review of #78) a times-only entry waits for a reading instead of inheriting "is an offer" from the row that
    quotes it; a row whose replacement ingest refuses is kept; a family of wordings is one reading and one row per
    window; two URLs of one list write one set of rows."""
    con = fresh_db()
    legacy(con, "old_join", "Happy hour, every day 4-7pm", None, "16:00", "19:00", "join us for happy hour!", [])
    legacy(con, "old_hh", "$2 off cocktails, every day 3-6pm", None, "15:00", "18:00",
           "cocktail happy hour 'til 6pm. $2 off select cocktails!", [{"name": "cocktails", "price": None}])
    legacy(con, "old_pct", "50% appetizer, Tuesday", [1], "11:00", "21:00", "50% appetizer", [])

    def ents(d):
        es = ["join us for happy hour! 04:00 pm - 07:00 pm"]
        if d.weekday() < 5:
            es.append(HH[d.weekday()] + (" 12:00 pm - 06:00 pm" if d.weekday() == 4 else " 03:00 pm - 06:00 pm"))
        if d.weekday() == 1:
            es.append("50% appetizer 11:00 am - 09:00 pm")
        return es
    text = week(FRI, ents)
    work = rolling.read_page(con, URL, text, FRI, "node/7")
    real_ingest = rolling._ingest

    def ingest_refusing_pct(con_, work_, rows, cls, raw):
        return real_ingest(con_, work_, [r for r in rows if "50%" not in work_["state"][r[1]]["text"]], cls, raw)
    rolling._ingest = ingest_refusing_pct
    try:
        res = rolling.write_page(con, work, page_raw=page_html(text))
    finally:
        rolling._ingest = real_ingest
    con.commit()
    k_join = next(k for k, s in work["state"].items() if s["text"].startswith("join us"))
    assert k_join in [k for k in work["state"] if k not in rolling.cache_get(con, "kettle.test", [k_join])]
    st = {r[0]: r[1] for r in con.execute("SELECT deal_id, status FROM deals WHERE deal_id LIKE 'old_%'")}
    # the times-only row waits (no reading); the refused 50% row is kept; the happy hour (one family, seeded from the
    # row quoting its Thursday wording) replaces the old every-day row with Mon-Thu 3-6pm and Fri 12-6pm
    assert st["old_join"] == "active" and st["old_pct"] == "active", st
    assert res["kept_refused"] == 1 and res["families"] == 1, res
    hh = sorted((r[0], r[1], r[2]) for r in con.execute(
        "SELECT days, start_time, end_time FROM deals WHERE status='active' AND deal_id LIKE 'r%' AND title LIKE '%$2 off%'"))
    assert hh == [("[0, 1, 2, 3]", "15:00", "18:00"), ("[4]", "12:00", "18:00")], hh
    # a second URL of the same list on the site: the same rows (ids per site), nothing new, nothing retired
    n = con.execute("SELECT COUNT(*) FROM deals WHERE status='active'").fetchone()[0]
    url2 = "https://kettle.test/happy-hours-specials"
    w2 = rolling.read_page(con, url2, text, FRI, "node/7")
    r2 = rolling.write_page(con, w2, page_raw=page_html(text))
    con.commit()
    assert r2["retired_own"] == 0 and set(r2["stored_ids"]) <= set(res["stored_ids"]), (r2, res["stored_ids"])
    assert con.execute("SELECT COUNT(*) FROM deals WHERE status='active'").fetchone()[0] == n


def test_after78_a_notice_for_one_date_never_retires_the_standing_row_it_quotes():
    """(2026-11-27, after #78) Cafe Bloom's page listed one date: "postponed: daily happy hour | $7 sangria, margaritas,
    & mimosas 01:00 pm - 06:00 pm". The notice rule rightly made the entry no offer, and the rebuild then retired the
    stored "Daily happy hour 1-6pm: $7 sangria ..." row as "not an offer" with no replacement. A notice says nothing
    about the standing offer: the row it quotes is kept (as for an entry waiting for a reading)."""
    con = fresh_db()
    legacy(con, "old_daily", "Daily happy hour 1-6pm: $7 sangria, margaritas and mimosas", None, "13:00", "18:00",
           "daily happy hour | $7 sangria, margaritas, & mimosas 01:00 pm - 06:00 pm",
           [{"name": "sangria", "price": 7}])
    text = week(FRI, lambda d: ["postponed: daily happy hour | $7 sangria, margaritas, & mimosas 01:00 pm - 06:00 pm"]
                if d == FRI else [], n=1)
    work = rolling.read_page(con, URL, text, FRI, "node/7")
    assert work and work["fits"], work and work.get("misfits")
    k = next(iter(work["state"]))
    assert work["matched"].get(k) == ["old_daily"], work["matched"]
    res = rolling.write_page(con, work, page_raw=page_html(text), classify_fn=fake_classify)
    con.commit()
    assert res["not_offer"] == 1 and res["kept_notice"] == 1 and res["replaced"] == 0, res
    assert con.execute("SELECT status FROM deals WHERE deal_id='old_daily'").fetchone()[0] == "active"
    assert CALLS == [], "a notice is never sent to the model"
    # (review of #79) kept but held: the page says the offer is off for now, so it is not served (and not retired)
    from dealfinder.atlas import doubt
    assert doubt.doubts(con, ["old_daily"]) == {"old_daily": "notice"}
    began = con.execute("SELECT verdict_at FROM deal_refresh WHERE deal_id='old_daily'").fetchone()[0]
    rolling.write_page(con, rolling.read_page(con, URL, text, FRI, "node/7"), page_raw=page_html(text),
                       classify_fn=fake_classify)
    con.commit()
    assert doubt.doubts(con, ["old_daily"]) == {"old_daily": "notice"}, "idempotent"
    assert con.execute("SELECT verdict_at FROM deal_refresh WHERE deal_id='old_daily'").fetchone()[0] == began
    rolling.clear_notice(con, "old_daily")
    assert doubt.doubts(con, ["old_daily"]) == {}
    pl = rolling.plan(work, {}, ["node/7"], set())
    assert pl["notice"] == [k] and pl["not_offer"] == [k] and not pl["rows"], pl


def test_a_failed_reading_leaves_the_entries_unjudged_and_unserved():
    con = fresh_db()
    text = week(FRI, standard)
    work = rolling.read_page(con, URL, text, FRI, "node/7")

    def failing(venue, entries):
        return {}, {"error": "LLMError: timeout", "cost_usd": 0.0}
    res = rolling.write_page(con, work, page_raw=page_html(text), classify_fn=failing)
    con.commit()
    assert res["calls"] == 1 and res["rows"] == 0 and res["waiting"] == 4, res
    assert con.execute("SELECT COUNT(*) FROM deals WHERE deal_id LIKE 'r%'").fetchone()[0] == 0
    assert con.execute("SELECT COUNT(*) FROM rolling_cache").fetchone()[0] == 0
    # no room for a call (the run's --usd or upkeep's daily cap): no call, nothing written
    res2 = rolling.write_page(con, work, page_raw=page_html(text), classify_fn=lambda v, e: (None, {}))
    assert res2["calls"] == 0 and res2["rows"] == 0, res2


def test_rebuild_job_from_stored_text_dry_run_then_apply():
    con = fresh_db()
    legacy(con, "old_cans", "$5 cans daily", None, "11:00", "02:00", "$5 16oz copper cans",
           [{"name": "copper can", "price": 5}])
    text = week(FRI, standard)
    con.execute("INSERT INTO site_page (url, site, role, venue_id, text, chars, read_at, src, status) VALUES "
                "(?, 'kettle.test', 'other', 'node/7', ?, ?, '2031-03-07T15:00:00+00:00', 'watch', 'ok')",
                (URL, text.encode(), len(text)))
    con.commit()
    out = rolling.rebuild(con, dry_run=True)
    # ("daily" reaches past the cans entry's Fri / Sat while three entries wait for a reading: kept until they are read)
    assert out["lists_fit"] == 1 and out["active_before"] == 1 and out["replaced"] == 0, out
    assert out["kept_uncovered"] == 1, out
    assert con.execute("SELECT status FROM deals WHERE deal_id='old_cans'").fetchone()[0] == "active"
    ov = con.execute("SELECT COUNT(*) FROM deal_override").fetchone()[0]
    out = rolling.rebuild(con, dry_run=False)
    assert out["rows_stored"] == 1 and out["waiting"] == 3 and out["calls"] == 0, out     # no model in the rebuild
    assert con.execute("SELECT status FROM deals WHERE deal_id='old_cans'").fetchone()[0] == "active"
    assert tuple(con.execute("SELECT kind, read_on FROM rolling_page").fetchone()) == ("list", "2031-03-07")
    # (review of #78) a second apply changes nothing: no row stored or retired anew, no change logged
    n = [con.execute(q).fetchone()[0] for q in ("SELECT COUNT(*) FROM deals WHERE status='active'",
                                                 "SELECT COUNT(*) FROM deal_change", "SELECT COUNT(*) FROM rolling_cache")]
    again = rolling.rebuild(con, dry_run=False)
    assert again["replaced"] == again["retired_own"] == 0, again
    assert n == [con.execute(q).fetchone()[0] for q in ("SELECT COUNT(*) FROM deals WHERE status='active'",
                                                         "SELECT COUNT(*) FROM deal_change",
                                                         "SELECT COUNT(*) FROM rolling_cache")], n
    assert con.execute("SELECT COUNT(*) FROM deal_override").fetchone()[0] == ov


# ---------------------------------------------------------------------------------------------- the refresh
class Site:
    def __init__(self, pages):
        self.pages, self.log = dict(pages), []

    def handler(self, req):
        self.log.append(req.url.path)
        if req.url.path == "/robots.txt":
            return lf.httpx.Response(404)
        body = self.pages.get(req.url.path)
        return lf.httpx.Response(200, html=body) if body else lf.httpx.Response(404)


def run_refresh(site):
    real_client, real_today, real_cls = lf.client, discover._local_today, rolling.classify
    extract = []
    real_rows = discover._extract_rows

    def client(limits=None, **kw):
        kw.pop("limits", None)
        return lf.httpx.AsyncClient(transport=lf.httpx.MockTransport(site.handler), **kw)
    lf.client = client
    discover._local_today = lambda lat, lon: datetime(FRI.year, FRI.month, FRI.day, 9, 0, tzinfo=timezone.utc)
    rolling.classify = fake_classify
    discover._extract_rows = lambda *a, **k: (extract.append(a[0][0]["text"]) or ([], {"cost_usd": 0.0}))
    try:
        return refresh.run(due_only=False), extract
    finally:
        lf.client, discover._local_today, rolling.classify, discover._extract_rows = real_client, real_today, real_cls, \
            real_rows


def test_the_refresh_hands_a_rolling_list_to_the_parser_and_sends_nothing_to_extraction():
    con = fresh_db()
    legacy(con, "old_taco", "Taco tuesday $2 tacos every day", None, "16:00", "21:00", "taco tuesday $2 tacos",
           [{"name": "taco", "price": 2}])
    out, extract = run_refresh(Site({"/specials": page_html(week(FRI, standard))}))
    assert extract == [], extract
    assert out["rolling"]["lists"] == 1 and out["rolling"]["replaced"] == 1, out.get("rolling")
    assert out["deals"].get("rolling_left") == 1 and not out["deals"]["absent_first"], out["deals"]
    taco = con.execute("SELECT days, start_time FROM deals WHERE status='active' AND title LIKE 'Taco tuesday%'"
                       ).fetchall()
    assert [tuple(r) for r in taco] == [("[1]", "16:00")], taco
    assert con.execute("SELECT status FROM deals WHERE deal_id='old_taco'").fetchone()[0] == "expired"
    # the next run reads the same rolled page: the parser's rows are found as listed (no miss, no verdict)
    out2, extract2 = run_refresh(Site({"/specials": page_html(week(FRI, standard))}))
    assert extract2 == [] and out2["deals"]["confirmed"].get("rolling", 0) >= 1, out2["deals"]
    assert out2["rolling"]["calls"] == 0, out2["rolling"]


def test_the_switch_off_leaves_the_page_to_the_change_checker():
    con = fresh_db()
    legacy(con, "old_taco", "Taco tuesday $2 tacos every day", None, "16:00", "21:00", "taco tuesday $2 tacos",
           [{"name": "taco", "price": 2}])
    os.environ["ATLAS_ROLLING_PARSER"] = "0"
    try:
        out, _ = run_refresh(Site({"/specials": page_html(week(FRI, standard))}))
    finally:
        os.environ.pop("ATLAS_ROLLING_PARSER", None)
    assert "rolling" not in out and con.execute("SELECT COUNT(*) FROM rolling_entry").fetchone()[0] == 0
    assert con.execute("SELECT status FROM deals WHERE deal_id='old_taco'").fetchone()[0] == "active"



# ---------------------------------------------------------------------------------------------- with the hold on doubt
# (merge of #78 into #77) the hold on doubt (atlas/doubt.py) and the days-erasure block (writer.days_erased) were built
# for the snippet path; a parser row's schedule is the page's structure, and a parser read contradicts a snippet miss
MARG = "$6 house margaritas 04:00 pm - 07:00 pm"


def test_a_parser_rows_days_may_grow_to_every_day_and_are_never_held_as_erased_or_unlocated():
    from dealfinder.atlas import doubt
    con = fresh_db()
    t1 = week(FRI, lambda d: [MARG] if d.weekday() == 4 else [CANS])
    w1 = rolling.read_page(con, URL, t1, FRI, "node/7")
    r1 = rolling.write_page(con, w1, page_raw=page_html(t1), classify_fn=fake_classify)
    con.commit()
    marg = con.execute("SELECT deal_id, days FROM deals WHERE status='active' AND title LIKE '$6 house margaritas%'"
                       ).fetchall()
    assert [r[1] for r in marg] == ["[4]"], marg
    did = marg[0][0]
    # a week later the venue lists it every day: the same id (its window), days Fri -> Fri+Sat -> every day
    for start, entries_of, want in ((FRI + timedelta(days=7), lambda d: [MARG] if d.weekday() in (4, 5) else [CANS],
                                     "[4, 5]"),
                                    (FRI + timedelta(days=14), lambda d: [MARG], None)):
        t = week(start, entries_of)
        lf.CACHE.clear()
        w = rolling.read_page(con, URL, t, start, "node/7")
        r = rolling.write_page(con, w, page_raw=page_html(t), classify_fn=fake_classify)
        con.commit()
        assert did in r["stored_ids"], (r, did)
        got = con.execute("SELECT status, days FROM deals WHERE deal_id=?", (did,)).fetchone()
        assert tuple(got) == ("active", want), (got, want)
    bad = con.execute("SELECT status, reason FROM deal_change WHERE old_deal_id=? AND status IN ('held', 'unverified')",
                      (did,)).fetchall()
    assert bad == [], bad
    assert doubt.doubts(con, [did]) == {}, doubt.doubts(con, [did])
    # a change-checker row is still guarded as before: stated days to none is refused
    legacy(con, "old_mon", "$5 cans Mon", [0], "11:00", "02:00", "$5 16oz copper cans", [{"name": "can", "price": 5}])
    from dealfinder.atlas import writer
    before = writer.terms_of(con, "old_mon")
    assert writer.days_erased(before, dict(before, days=None), "$5 16oz copper cans")
    assert r1["stored"] >= 1


def test_a_parser_read_clears_a_stale_doubt_and_a_waiting_row_keeps_its_own():
    from dealfinder.atlas import doubt, writer
    con = fresh_db()
    t = week(FRI, standard)
    w = rolling.read_page(con, URL, t, FRI, "node/7")
    rolling.write_page(con, w, page_raw=page_html(t), classify_fn=fake_classify)
    con.commit()
    did = con.execute("SELECT deal_id FROM deals WHERE status='active' AND title LIKE '$5 16oz copper cans%'"
                      ).fetchone()[0]
    # a rewrite doubt left over (new weekdays the snippet path's guard found nowhere near the quote); its records are
    # dated in the past so that recheck's `verified` (stamped now) is the newer record, whatever the day of the run
    t0 = writer.terms_of(con, did)
    assert t0["days"] == [4, 5], t0
    writer.log_change(con, did, "rewritten", "refresh", dict(t0, days=[4]), t0, URL, at="2020-03-06T10:00:00+00:00")
    writer.log_change(con, did, "unverified", "refresh", dict(t0, days=[4]), t0, URL, at="2020-03-06T10:00:01+00:00",
                      reason="unlocated: days [4, 5]: not stated for this offer on the page")
    con.execute("UPDATE deal_refresh SET verdict='absent', misses=1, first_miss_at='2031-03-06T10:00:00+00:00' "
                "WHERE deal_id=?", (did,))
    con.commit()
    assert doubt.doubts(con, [did]) == {did: "rewrite_unlocated"}, doubt.doubts(con, [did])
    # the parser's next read confirms it (refresh._present, how 'rolling'): the days are the page's structure
    assert doubt.recheck(con, did, t, URL, "rolling")
    con.execute("UPDATE deal_refresh SET verdict='present', misses=0, first_miss_at=NULL WHERE deal_id=?", (did,))
    con.commit()
    assert doubt.doubts(con, [did]) == {}, doubt.doubts(con, [did])
    # a change-checker row waiting for the parser's reading of its entry (no terms in the entry's words: not seeded)
    con2 = fresh_db()
    hh = "happy hour at the bar 03:00 pm - 06:00 pm"
    legacy(con2, "old_hh", "Happy hour daily 3-6pm", None, "15:00", "18:00", "happy hour at the bar")
    legacy(con2, "old_hh2", "Happy hour daily 3-6pm", None, "15:00", "18:00", "happy hour at the bar")
    legacy(con2, "old_off", "$9 burger, Friday", [4], None, None, "$9 smash burger with fries")
    for i, v, how in (("old_hh", "absent", "quote"), ("old_hh2", "expiring", "kept:changed_invalid"),
                      ("old_off", "absent", "quote")):
        con2.execute("UPDATE deal_refresh SET verdict=?, how=?, misses=1, first_miss_at='2031-03-06T10:00:00+00:00', "
                     "last_miss_at='2031-03-06T10:00:00+00:00' WHERE deal_id=?", (v, how, i))
    con2.commit()
    t2 = week(FRI, lambda d: [hh, CANS])
    w2 = rolling.read_page(con2, URL, t2, FRI, "node/7")
    r2 = rolling.write_page(con2, w2, page_raw=page_html(t2))          # no reading: the happy hour waits
    con2.commit()
    assert r2["waiting"] >= 1 and con2.execute("SELECT status FROM deals WHERE deal_id='old_hh'").fetchone()[0] == \
        "active", r2
    got = doubt.doubts(con2, ["old_hh", "old_hh2", "old_off"])
    # a change-checker row kept while its entry waits keeps its doubts (its terms are the snippet path's, replaced
    # once the entry is read), whether or not the parser lists its quote
    assert got == {"old_hh": "open_miss", "old_hh2": "verdict_unapplied", "old_off": "open_miss"}, got


def test_review_merge77_only_the_parsers_ingest_carries_a_fixed_schedule_and_a_parser_read_still_checks_prices():
    from dealfinder.atlas import discover, doubt, writer
    # a model row (or any other source's) that carries `_fixed` is not a parser row: no fixed schedule, no exemption
    raw = {"_fixed": {"days": [4], "start_time": "16:00", "end_time": "19:00"}, "_fixed_id": "x"}
    assert discover.fixed_of("rolling:example.test/specials", raw)
    for key in ("refresh", "watch", "brand:kfc", "cell:abc", None, "rollingx:page"):
        assert not discover.fixed_of(key, raw), key
    assert not discover.fixed_of("rolling:p", {"_fixed": "yes"}) and not discover.fixed_of("rolling:p", {})
    # a parser read clears a rewrite doubt only when the row's price is on the page
    con = fresh_db()
    t = week(FRI, standard)
    w = rolling.read_page(con, URL, t, FRI, "node/7")
    rolling.write_page(con, w, page_raw=page_html(t), classify_fn=fake_classify)
    con.commit()
    did = con.execute("SELECT deal_id FROM deals WHERE status='active' AND title LIKE '$5 16oz copper cans%'"
                      ).fetchone()[0]
    t0 = writer.terms_of(con, did)
    assert any(i.get("price") == 5 for i in t0["items"]), t0
    old = dict(t0, price=4.0, items=[dict(i, price=4.0) for i in t0["items"]])      # the price moved $4 -> $5
    writer.log_change(con, did, "rewritten", "refresh", old, t0, URL, at="2020-03-06T10:00:00+00:00")
    writer.log_change(con, did, "unverified", "refresh", old, t0, URL, at="2020-03-06T10:00:01+00:00",
                      reason="unlocated: days [4, 5]: not stated for this offer on the page")
    con.commit()
    assert doubt.doubts(con, [did]) == {did: "rewrite_unlocated"}
    assert not doubt.recheck(con, did, t.replace("$5 16oz", "$7 16oz"), URL, "rolling"), "the page prices it otherwise"
    assert doubt.doubts(con, [did]) == {did: "rewrite_unlocated"}
    assert doubt.recheck(con, did, t, URL, "rolling")
    assert doubt.doubts(con, [did]) == {}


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
