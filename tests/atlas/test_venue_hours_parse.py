#!/usr/bin/env python3
"""(2026-12-01, final review of #98) The opening hours `jobs venue-facts` reads off a venue's own pages
(venue_facts.page_hours, venues.hours_read, venues.closed_days_from_page). The review found 27 of 40 venues right; the
commonest error gave an open day "closed" ("tuesday closed wednesday 3 p.m. - 9 p.m." read Wednesday closed). The
rule these tests hold: a misread may only take an "on" away (a closed or narrower day, or unknown), and an unclear
line is unknown, never closed. The snippets are the shapes of real saved pages (docs/DECISIONS.md "Venue hours
parser"). Offline: pure functions, network blocked, no model.

    .venv/bin/python tests/atlas/test_venue_hours_parse.py
"""
import _nomodel  # noqa: F401  (review of #81) first: no test reaches a model (tests/atlas/_nomodel.py)
import os
import socket
import sys
import tempfile
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TMP = Path(tempfile.mkdtemp(prefix="atlas-venue-hours-"))
os.environ["DEALFINDER_ATLAS_DB"] = str(TMP / "atlas.db")
os.environ["ATLAS_OSM_EXTRACT"] = "0"
sys.path.insert(0, str(ROOT))

_connect = socket.socket.connect


def _guard(self, addr):
    if isinstance(addr, tuple) and addr and str(addr[0]) not in ("127.0.0.1", "::1", "localhost"):
        raise AssertionError(f"network connection attempted: {addr}")
    return _connect(self, addr)


socket.socket.connect = _guard

from dealfinder.atlas import venue_facts as F, venues as V  # noqa: E402

C = "closed"


def h(a, b):
    """'15:00', '21:30' -> [[900, 1290]] (an end at or before the start is the next day)."""
    x = int(a[:2]) * 60 + int(a[3:])
    y = int(b[:2]) * 60 + int(b[3:])
    return [[x, y if y > x else y + 1440]]


def week(*days):
    return {i: d for i, d in enumerate(days) if d is not None}


# (text, address, truth {dow: spans | "closed"}; a day left out of the truth is unknown)
SHAPES = {
    "reviewer: tuesday closed wednesday 3 p.m.": (
        "hours monday 3 p.m. - 9 p.m. tuesday closed wednesday 3 p.m. - 9 p.m. thursday 3 p.m. - 9 p.m. "
        "friday 3 p.m. - 11 p.m. saturday noon - 11 p.m. sunday noon - 8 p.m.", None,
        week(h("15:00", "21:00"), C, h("15:00", "21:00"), h("15:00", "21:00"), h("15:00", "23:00"),
             h("12:00", "23:00"), h("12:00", "20:00"))),
    "day list, monday closed (Mirabella)": (
        "get directions see hours sunday 11:00 am - 9:00 pm monday closed tuesday 3:00 pm - 10:00 pm wednesday "
        "3:00 pm - 10:00 pm thursday 3:00 pm - 10:00 pm friday 3:00 pm - 10:00 pm saturday 3:00 pm - 10:00 pm "
        "loading today's hours", "3454 W Addison St",
        week(C, *[h("15:00", "22:00")] * 5, h("11:00", "21:00"))),
    "monday & tuesday | closed wednesday | 2:00 pm (Sor Juana)": (
        "location 1908 canton st. dallas, tx 75201 hours monday & tuesday | closed wednesday | 2:00 pm - 10:00 pm "
        "thursday | 2:00 pm - 10:30 pm friday | 12:00 pm - 12:30 am saturday | 12:00 pm - 12:30 am sunday | "
        "12:00 pm - 10:00 pm contact", "1908 Canton Street",
        week(C, C, h("14:00", "22:00"), h("14:00", "22:30"), h("12:00", "00:30"), h("12:00", "00:30"),
             h("12:00", "22:00"))),
    "split shift with a middle dot (Khau Gully)": (
        "visit 25188 i-45, spring monday closed tuesday 11:00 am - 3:00 pm · 5:00 pm - 9:00 pm wednesday 11:00 am "
        "- 3:00 pm · 5:00 pm - 9:00 pm thursday 11:00 am - 3:00 pm · 5:00 pm - 9:00 pm friday 11:00 am - 3:00 pm "
        "· 5:00 pm - 9:00 pm saturday 11:00 am - 3:00 pm · 5:00 pm - 9:00 pm sunday 11:00 am - 3:00 pm · 5:00 pm "
        "- 9:00 pm call (281) 555-0120", "25188 I-45",
        week(C, *[[[660, 900], [1020, 1260]]] * 6)),
    "monday closed, sunday closed (Rustica)": (
        "dinner service only. closed sundays and mondays. hours tuesday 4:00 - 9:00 pm full weekly hours monday "
        "closed tuesday 4:00 - 9:00 pm wednesday 4:00 - 9:00 pm thursday 4:00 - 9:00 pm friday 4:00 - 9:00 pm "
        "saturday 4:00 - 9:00 pm sunday closed rustica", "211 N 8th St",
        week(C, *[h("16:00", "21:00")] * 5, C)),
    "out of order, mon closed tuesday 1:00pm (Giuliana's)": (
        "hours of operation friday & saturday 12:00pm - 10:00pm sunday 1:00pm - 8:00pm mon closed tuesday 1:00pm "
        "- 9:00pm wednesday & thursday 12:00pm - 9:00pm 4105 hylan blvd staten island", None,
        week(C, h("13:00", "21:00"), h("12:00", "21:00"), h("12:00", "21:00"), h("12:00", "22:00"),
             h("12:00", "22:00"), h("13:00", "20:00"))),
    "unread abbreviations are unknown, not closed (Gossip Grill)": (
        "find us 1220 university ave, san diego, ca 92103 gossip hours* mon: closed t, w, th: 2pm - 12am fri: 2pm "
        "- 2am sat: 11am - 2am sun: 11am - 10pm happy hour: 2pm - 6pm", "1220 University Avenue",
        week(C, None, None, None, h("14:00", "02:00"), h("11:00", "02:00"), h("11:00", "22:00"))),
    "restaurant & bar hours beside kitchen hours, a split day name (Mirella's)": (
        "2056 w division st, chicago, il 60622 restaurant & bar hours monday & wednesday: 4:00 pm - 11:00 pm "
        "t hursday: 4:00 pm - 12:00 am friday: 4:00 pm - 1:00 am saturday: 10:00 am - 1:00 am sunday: 10:00 am - "
        "11:00 pm tuesday: closed kitchen hours monday, wednesday & thursday: 4:00 pm - 10:00 pm friday: 4:00 pm - "
        "11:00 pm saturday & sunday: 10:00 am - 11:00 pm brunch & breakfast saturday & sunday: 10:00 am - 3:00 pm",
        "2056 West Division Street",
        week(h("16:00", "23:00"), C, h("16:00", "23:00"), h("16:00", "00:00"), h("16:00", "01:00"),
             h("10:00", "01:00"), h("10:00", "23:00"))),
    "dinner and weekend brunch blocks (Kome Nori)": (
        "reservation hours dinner mon - thur & sun :5:00pm - 10:30pm(last seating at 9:00pm) fri & sat : 5:00pm - "
        "11:30pm(last seating at 10:00pm) weekend brunch sat & sun : 12:00pm - 3:30pm(last seating at 2:30pm) "
        "instagram", None,
        week(*[h("17:00", "22:30")] * 4, h("17:00", "23:30"), [[720, 930], [1020, 1410]], [[720, 930], [1020, 1350]])),
    "a list split by a holiday note: the left-out days are unknown (Peter Piper)": (
        "peter piper pizza phoenix, arizona hours tuesday 11:00am - 9:00pm wednesday 11:00am - 9:00pm thursday "
        "holiday hours closed friday 11:00am - 11:00pm saturday 10:00am - 11:00pm sunday 11:00am - 9:00pm monday "
        "11:00am - 9:00pm lunch buffet m-f 11am - 2pm central & southern 6040 s central avenue phoenix, az 85040",
        "6040 South Central Avenue",
        week(h("11:00", "21:00"), h("11:00", "21:00"), h("11:00", "21:00"), None, h("11:00", "23:00"),
             h("10:00", "23:00"), h("11:00", "21:00"))),
    "'weds.' and a happy hour labelled after its times, several branches (Kilowatt)": (
        "every wednesday - saturday | 4pm to 6pm happy hour km ocean beach kilowatt kearny mesa 7576 clairemont mesa "
        "blvd. san diego, ca 92111 (858) 555-0123 -directions- mon. not open tues. 4pm - 10pm weds. 4pm - 11pm "
        "thurs. 4pm - 11pm fri. 2pm - 12am sat. 2pm - 12am sun. 2pm - 9pm kilowatt ocean beach 1875 cable street san "
        "diego, ca 92107 (619) 555-0121 -directions- mon. 12pm - 11pm tues. 12pm - 11pm weds. 12pm - 11pm thurs. "
        "12pm - 11pm fri. 12pm - 12am sat. 12pm - 12am sun. 12pm - 11pm",
        "7576 Clairemont Mesa Boulevard, San Diego",
        week(C, h("16:00", "22:00"), h("16:00", "23:00"), h("16:00", "23:00"), h("14:00", "00:00"),
             h("14:00", "00:00"), h("14:00", "21:00"))),
    "lunch and dinner shifts, a bare 'a' is the next word (Percy)": (
        "percy gift cards 400 s. 4th street, boise, id 83702 208.555.0120 monday - friday 11-4 / 4-9:30 saturday "
        "10-2:30 / 4-9:30 sunday 10am-2:30 / 4-8:30 a concept by whg sidequest", "400 South 4th Street",
        week(*[h("11:00", "21:30")] * 5, [[600, 870], [960, 1290]], [[600, 870], [960, 1230]])),
    "split shift with a semicolon (Gelone)": (
        "info 650 ridge road, lyndhurst, nj 07071 (201) 555-0121 hours mon closed tues 11:30am-2:30pm; 4-10pm wed "
        "11:30am-2:30pm; 4-10pm thurs 11:30am-2:30pm; 4-10pm fri 11:30am-2:30pm; 4:30pm-11pm sat 4:30pm-11pm sun "
        "5pm-9pm to-go hours start at 2pm", "650 Ridge Rd",
        week(C, *[[[690, 870], [960, 1320]]] * 3, [[690, 870], [990, 1380]], h("16:30", "23:00"), h("17:00", "21:00"))),
    "an offer's schedule is not the venue's hours (Brewdog lunch club)": (
        "lunch club available monday-sunday | 11:00 am-4:00 pm goodbye, disappointing lunches. offer valid at "
        "participating brewdog usa locations. available monday-sunday | 11:00 am-4:00 pm patriot burger", None, {}),
    "a happy hour line never overrides a day (White Oak)": (
        "happy hour lunch menu dinner menu happy hours monday - wednesday: 12pm - 7pm thursday: all day friday: "
        "12pm - 7pm cocktails foxy sangria $ 16", None, {}),
    "a cocktail hour's '5 - 6.30 pm' is not 5am - 6:30pm (Books and Records)": (
        "cocktail hour sips wednesday all night | thurs - sun 5 - 6.30 pm wednesday all night | thurs - sun 5 - "
        "6.30 pm old margarita", None, {}),
}


def _check(name, got, truth):
    """Every day: right, or an error that only takes an "on" away (unknown, closed, or narrower)."""
    errs = []
    for d in range(7):
        g, t = got.get(d), truth.get(d)
        if g == t:
            continue
        if t == C and isinstance(g, list):
            errs.append(f"day {d}: closed read open {g}")
        elif isinstance(t, list) and isinstance(g, list):
            if any(not any(a <= m < b for a, b in t) for x, y in g for m in range(x, y)):
                errs.append(f"day {d}: open outside the stated hours {g} vs {t}")
        elif t is None and isinstance(g, list):
            errs.append(f"day {d}: hours read where the page states none {g}")
    return errs


def test_shapes_read_right():
    bad = []
    for name, (text, addr, truth) in SHAPES.items():
        got = F.page_hours(text, addr) or {}
        if {d: v for d, v in got.items()} != truth:
            bad.append(f"{name}: got {got}, want {truth}")
    assert not bad, "\n".join(bad)


def test_errors_only_remove_on():
    # the guard's invariant, on the shapes and on every prefix of them (a page cut short mid-list)
    bad = []
    for name, (text, addr, truth) in SHAPES.items():
        words = text.split(" ")
        for n in range(8, len(words) + 1, 3):
            got = F.page_hours(" ".join(words[:n]), addr) or {}
            for e in _check(name, got, truth):
                bad.append(f"{name} [{n} words]: {e}")
    assert not bad, "\n".join(bad[:20])


def test_closed_rule_belongs_to_the_day_before():
    t = "hours tuesday closed wednesday 3 p.m. - 9 p.m."
    assert V.closed_days_from_page(t) == [1], V.closed_days_from_page(t)
    assert V.closed_days_from_page("monday closed tuesday 11:00 am - 3:00 pm") == [0]
    assert V.closed_days_from_page("mon closed tuesday 1:00pm - 9:00pm") == [0]
    # still read: a weekday rule with no hours after it, and a list of closed days
    assert V.closed_days_from_page("open tuesday through sunday, closed monday") == [0]
    assert V.closed_days_from_page("we are closed sundays and mondays.") == [0, 6]
    assert V.closed_days_from_page("tuesday | closed") == [1]
    # a date is not a weekday rule
    assert V.closed_days_from_page("we will be closed monday, november 9 for a private event") == []


def test_short_span_without_meridiem_is_unknown():
    assert V._h_span("5", "6.30 pm") is None            # a 90-minute happy hour, never 5am-6:30pm
    assert V._h_span("5", "10pm") == "17:00-22:00"      # an evening opening still reads
    assert V._h_span("11", "10pm") == "11:00-22:00"
    assert V._h_span("11", "2am") == "11:00-02:00"
    # the shortest believable reading, never the longest: not 5pm-9am, not 11am-3am
    assert V._h_span("5", "9") == "17:00-21:00", V._h_span("5", "9")
    assert V._h_span("11am", "3") == "11:00-15:00", V._h_span("11am", "3")
    assert V._h_span("5pm", "2") == "17:00-02:00", V._h_span("5pm", "2")


def test_midnight_opening_slip_is_unknown():
    # (Shanghai 21) "open daily 11:00 am to 8:30 pm" above a list of "12:00 am - 8:30 pm": never open from midnight
    text = ("open daily 11:00 am to 8:30 pm menu opening hours monday 12:00 am - 8:30 pm tuesday 12:00 am - 8:30 pm "
            "wednesday 12:00 am - 8:30 pm thursday 12:00 am - 8:30 pm friday 12:00 am - 8:30 pm saturday 12:00 am - "
            "8:30 pm sunday 12:00 am - 8:30 pm copyright")
    words = text.split(" ")
    for n in range(8, len(words) + 1):
        got = F.page_hours(" ".join(words[:n]), None) or {}
        for d, v in got.items():
            assert not (isinstance(v, list) and any(a < 660 for a, _b in v)), (n, d, v)


def test_temporary_and_holiday_notes_do_not_change_the_week():
    # "closed thanksgiving day + fri, nov 26th" and "christmas day: closed" are dates, not weekdays
    text = ("hours: closed thanksgiving day + fri, nov 26th sun & mon : closed fri, sat : 11:00 am - 9:00 pm tue, "
            "wed, thur : 11:00 am - 8:00 pm christmas day: closed")
    got = F.page_hours(text, None) or {}
    assert got.get(0) == C and got.get(6) == C, got
    for d in (1, 2, 3, 4, 5):
        assert got.get(d) != C, (d, got)


def test_facts_two_pages_disagree_is_ambiguous_not_open():
    a = ("hours monday closed tuesday 11:00 am - 9:00 pm wednesday 11:00 am - 9:00 pm thursday 11:00 am - 9:00 pm "
         "friday 11:00 am - 10:00 pm saturday 11:00 am - 10:00 pm sunday 11:00 am - 9:00 pm")
    b = a.replace("monday closed", "monday 11:00 am - 9:00 pm")
    f = F.facts({"addr": None, "website": None}, [("https://x.example/", a), ("https://x.example/c", b)],
                date(2026, 12, 1))
    assert f["hours"]["0"] == "ambiguous", f["hours"]
    assert f["hours"]["1"] == [[660, 1260]], f["hours"]


def test_review100_time_first_days_then_closed_is_unclear():
    # Table, Donkey and Stick: "kitchen 'til 9pm sun-thurs, 10pm fri-sat closed monday" read Friday and Saturday closed
    t = "hours open 5pm-10pm kitchen 'til 9pm sun-thurs, 10pm fri-sat closed monday walk-ins welcome"
    assert V.closed_days_from_page(t) == [], V.closed_days_from_page(t)
    # still read: day-first lists, a day after with hours or its own "closed", the same days restated
    assert V.closed_days_from_page("monday 11am-10pm tuesday closed wednesday 11am-10pm") == [1]
    assert V.closed_days_from_page("mon-thu 5-10pm fri-sat 5-11pm sunday closed monday closed") == [0, 6]
    assert V.closed_days_from_page("happy hour tuesday - friday 3pm - 5pm monday: closed tuesday-thursday : 3pm - 11pm "
                                   "friday-saturday: 3pm - 12am sunday: 1pm - 9pm") == [0]
    assert V.closed_days_from_page("hours mon 5-10pm/bar 11pm tue closed wed food 5pm-10pm / bar 11pm") == [1]
    assert V.closed_days_from_page("11:00 pm - 03:00 am tuesday closed tuesday and wednesday but available for "
                                   "private parties. 11:00 am - 04:00 am wednesday closed tuesday and wednesday but "
                                   "available for private parties.") == [1, 2]
    assert V.closed_days_from_page("(623)555-0120, 0868 tuesday closed mon-sat: 11am - 9:30pm") == [1]


def test_a_day_the_page_also_gives_opening_hours_for_is_not_called_closed():
    """Two places on one page, the bakery's "Tue Closed" beside the house's "Mon - Thurs 7:00 am - 9:00 pm": whose day
    it is, is unclear. A happy hour, a kitchen or a trivia night on that day says nothing about the doors."""
    from dealfinder.atlas import discover
    venue = {"venue_id": "node/1", "addr": None, "website": "https://x.example/"}

    def closed(*pages):
        return discover.site_facts([(f"https://x.example/{i}", p) for i, p in enumerate(pages)], [venue])["node/1"]["hours"][3]
    own = "<h3>Hours</h3><p>Mon - Tue: Closed</p><p>Wed - Sun: 11:00 am - 9:00 pm</p>"
    assert closed(own) == [0, 1]
    other = "<h3>The Bakery</h3><p>Tuesday: 7:00 am - 2:00 pm</p>"
    assert closed(own + "<p>Call us for a table or to book the room upstairs, any time you like.</p>" + other) == [0]
    assert closed(own, other) == [0], "on another page of the site"
    # a full stop ends the sentence: it is Monday that is closed
    assert V.closed_days_from_page("the kitchen closes at 10pm and 9pm on sundays. closed mondays.") == [0]
    assert V.closed_days_from_page("sun. closed mon. 4pm - 9pm") == [6]
    assert closed(own + "<p>Happy hour Mon - Fri 3pm - 6pm</p><p>Tuesday trivia 7pm - 9pm</p>") == [0, 1]


def test_review100_guess_never_runs_past_4am_or_18_hours():
    # Coral Del Mar's happy hour "daily 3-5:30" was read 3pm-5:30am every day; a bakery's "5 - 1pm" 5pm-1pm
    assert V._h_span("3", "5:30") is None
    assert V._h_span("5", "1pm") == "05:00-13:00"
    assert V._h_span("6", "2") == "18:00-02:00" and V._h_span("6", "4") == "18:00-04:00"
    assert V._h_span("7", "1am") == "07:00-01:00" and V._h_span("5", "9") == "17:00-21:00"
    assert V._h_span("3pm", "5:30am") == "15:00-05:30"                  # an end written out is taken as written


def test_review100_opening_before_4am_closing_that_evening_is_unknown():
    # The Pomeroy: "saturday - sunday: 1am - 3:30pm (brunch) 4:30pm - 10:30pm (dinner)" (1am for 11am)
    t = ("hours monday - friday: 12pm - 4pm (lunch) 4pm - 10:30pm (dinner) saturday - sunday: 1am - 3:30pm (brunch) "
         "4:30pm - 10:30pm (dinner)")
    got = F.page_hours(t, None) or {}
    assert 5 not in got and 6 not in got, got


def test_review100_phone_hours_and_a_split_hour():
    # Telefèric: "restaurant opening hours mon to thu 1 1:30 am to 09:15 pm ... phone operating hours mon to sun 10:30 am
    # to 9:00 pm": the phone line's hours were read as the restaurant's (10:30am, an hour early), and "1 1:30" not at all
    t = ("restaurant opening hours mon to thu 1 1:30 am to 09:15 pm fri 11:30 am to 10:15 pm sat 11:00 am to 10:15 pm "
         "sun 11:00 am to 09:15pm phone operating hours mon to sun 10:30 am to 9:00 pm accessibility")
    assert V.hours_read(t)[0] == "Mo-Th 11:30-21:15; Fr 11:30-22:15; Sa 11:00-22:15; Su 11:00-21:15", V.hours_read(t)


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
