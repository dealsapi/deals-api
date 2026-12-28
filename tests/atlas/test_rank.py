#!/usr/bin/env python3
"""Atlas ranking tests: value ordering, time windows, factors, diversity, novelty, brand attach. Offline, no DB.

  .venv/bin/python tests/atlas/test_rank.py        (plain asserts; pytest is not required)
"""
import _nomodel  # noqa: F401  (review of #81) first: no test reaches a model (tests/atlas/_nomodel.py)
import json
import os
import re
import sys
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

os.environ["ATLAS_OSM_EXTRACT"] = "0"  # hermetic: never the machine's local OSM extract (data/cache/osm_extract.sqlite)
from dealfinder.atlas import rank as R  # noqa: E402

NY = ZoneInfo("America/New_York")
TUE = datetime(2026, 11, 10, 8, 0, tzinfo=NY)       # a Tuesday


def V(title, **kw):
    return R.value_of({"title": title, **kw})


# ------------------------------------------------------------------ value

def test_value_ordered_pairs():
    pairs = [
        (("$1 oysters", {}), ("$1 off all drinks", {})),                                    # the audit's example
        (("Half off everything at the bar", {}), ("Happy hour: drink specials", {})),
        (("Free 6pc wings with $10 purchase", {"gates": ["min_spend"]}), ("$3.99 6-inch with code", {"code": "SUB399"})),
        (("$5 drafts", {}), ("Happy hour", {})),
        (("$5 drafts", {}), ("$1 off drafts", {})),
        (("$2 tacos", {}), ("$14 burger", {})),
        (("$5 drafts, $7 margaritas, half-off oysters", {}), ("$5 drafts", {})),            # breadth: drinks and food
        (("BOGO burritos", {}), ("10% off burritos", {})),
        (("Half-price wine", {}), ("Half-price wine", {"gates": ["membership"]})),          # friction
        (("20% off your order", {}), ("20% off your order", {"gates": ["new_customer"]})),
        (("$10 off $20", {}), ("$10 off $60", {})),
        (("Free coffee", {}), ("Free coffee", {"gates": ["app", "min_spend"]})),
        (("$6 margaritas", {}), ("$12 margaritas", {})),
        (("$4 slice and a soda", {}), ("Lunch specials available", {})),
        (("50% off pizzas", {}), ("$2 off pizzas", {})),
    ]
    for (ta, ka), (tb, kb) in pairs:
        a, b = V(ta, **ka), V(tb, **kb)
        assert a > b, (ta, a, tb, b)


def test_value_bounds_vague_and_tiny():
    for t in ("", "Happy hour", "Daily specials", "Great deals every day!", "Happy hour: drink specials"):
        v = V(t)
        assert 0 < v <= 0.2, (t, v)                    # vague: low, never zero, never near the top
    assert V("$1 off all drinks") <= 0.2 and V("$2 off any sandwich") <= 0.4 and V("3% off your order") <= 0.2
    # a price needs evidence that it is a discount: a time limit (a weekly night, a happy hour) is evidence
    assert V("$1 oysters", days=[1]) >= 0.8 and V("$5 drafts", deal_type="happy_hour") >= 0.45
    assert V("$1 oysters") <= 0.4 and V("$5 drafts") <= 0.4, "an everyday price is a menu price"
    assert V("Gluten free menu") <= 0.2 and V("Free delivery") <= 0.2      # 'free' that is not a free item
    for t in ("$1 oysters", "Free everything forever", "100% off", "$0.01 beer"):
        assert 0 <= V(t) <= 1


def test_value_structured_items_and_json_strings():
    row = {"title": "Happy hour", "deal_type": "happy_hour",
           "items": '[{"name": "draft beer", "price": 5}, {"name": "oysters", "price": 1.5},'
                    ' {"name": "house wine", "price": 8}]'}
    as_list = {"title": "Happy hour", "deal_type": "happy_hour",
               "items": [{"name": "draft beer", "price": 5}, {"name": "oysters", "price": 1.5},
                         {"name": "house wine", "price": 8}]}
    assert R.value_of(row) == R.value_of(as_list) > 0.8
    assert R.value_of({"title": "Burger night", "items": [{"name": "burger", "price": 8, "regular_price": 16}]}) > \
        R.value_of({"title": "Burger night", "items": [{"name": "burger", "price": 14, "regular_price": 16}]})
    assert R.value_of({"title": "Lunch", "price": 9, "regular_price": 15}) > R.value_of({"title": "Lunch", "price": 14})
    assert R.value_of({"title": "Deal", "savings_pct": 50}) > R.value_of({"title": "Deal", "savings_pct": 10})
    assert R.value_of({"title": "x", "gates": '["app","code"]'}) == R.value_of({"title": "x", "gates": ["app", "code"]})
    assert R.value_of({"title": "x", "tags": {"gate": ["app"]}}) == R.value_of({"title": "x", "gates": ["app"]})
    # garbage in: never raises
    for junk in ({"title": None}, {"title": "x", "items": "not json"}, {"title": "x", "items": [None, 3, "beer"]},
                 {"title": "x", "price": "abc", "savings_pct": "nan"}, {}):
        assert 0 <= R.value_of(junk) <= 1
    assert R.value_of(row) == R.value_of(dict(row)), "deterministic"


def test_classify_table():
    for name, cls in [("draft beer", "beer"), ("house margarita", "margarita"), ("oysters", "oyster"),
                      ("street tacos", "taco"), ("cheese slice", "slice"), ("smash burger", "burger"),
                      ("drip coffee", "coffee"), ("breakfast sandwich", "breakfast_sandwich"),
                      ("glass of wine", "wine"), ("well drinks", "well"), ("lunch entree", "lunch")]:
        assert R.classify(name)[0] == cls, (name, R.classify(name))
    assert R.classify("zzz")[0] is None


# ------------------------------------------------------------------ time

HH = {"title": "Happy hour", "start_time": "16:00", "end_time": "19:00", "days": [0, 1, 2, 3, 4]}


def at(h, m=0, day=TUE):
    return day.replace(hour=h, minute=m)


def test_window_basic_states():
    s = R.time_status(HH, None, at(8))
    assert s["status"] == "later_today" and s["fit"] == 0.4 and "4-7pm" in s["text"], s      # 8 hours away
    assert R.time_status(HH, None, at(13, 30))["fit"] == 0.6                                 # 2.5 hours away
    s = R.time_status(HH, None, at(15))
    assert s["status"] == "starts_soon" and s["minutes"] == 60 and s["text"] == "starts at 4pm, until 7pm", s
    s = R.time_status(HH, None, at(17))
    assert s["status"] == "on_now" and s["minutes"] == 120 and s["fit"] == 1.0 and s["text"] == "on now until 7pm", s
    s = R.time_status(HH, None, at(18, 45))
    assert s["status"] == "on_now" and s["minutes"] == 15 and s["fit"] < 0.5 and s["text"] == "ends in 15 min", s
    s = R.time_status(HH, None, at(19))                      # over for today: tomorrow (Wed)
    assert s["status"] == "other_day" and s["text"] == "tomorrow 4-7pm" and s["fit"] == 0.25, s
    sat = TUE + timedelta(days=4)
    s = R.time_status(HH, None, at(17, day=sat))             # weekdays only, asked on Saturday
    assert s["status"] == "other_day" and s["text"].startswith("Mon"), s


def test_window_crossing_midnight():
    late = {"title": "Late night", "start_time": "22:00", "end_time": "02:00", "days": [1]}     # Tuesday night
    assert R.time_status(late, None, at(23))["status"] == "on_now"
    wed = TUE + timedelta(days=1)
    s = R.time_status(late, None, at(1, day=wed))            # 1am Wednesday: Tuesday's window is still running
    assert s["status"] == "on_now" and s["minutes"] == 60 and s["text"] == "on now until 2am", s
    s = R.time_status(late, None, at(3, day=wed))            # 3am Wednesday: over; next is next Tuesday
    assert s["status"] == "other_day", s
    mon = TUE - timedelta(days=1)
    assert R.time_status(late, None, at(1, day=TUE))["status"] != "on_now", "Monday night is not in days"
    assert R.time_status(late, None, at(23, day=mon))["status"] == "other_day"
    s = R.time_status(late, None, at(21, 30))
    assert s["status"] == "starts_soon" and s["minutes"] == 30, s
    allnight = {"start_time": "20:00", "end_time": "04:00"}
    assert R.time_status(allnight, None, at(2))["status"] == "on_now"
    assert R.time_status({"start_time": "17:00", "end_time": "24:00"}, None, at(23, 30))["minutes"] == 30


def test_happy_hour_without_hours_is_not_on_at_8am():
    hh = {"title": "Happy hour specials", "deal_type": "happy_hour", "tags": {"daypart": ["happy_hour"]}}
    s = R.time_status(hh, None, at(8))
    assert s["status"] != "on_now" and s["status"] == "later_today" and s["minutes"] is None, s
    assert "hours not listed" in s["text"]
    s = R.time_status(hh, None, at(16, 30))
    assert s["status"] == "on_now" and s["fit"] < 1.0 and s["certainty"] == "likely" and \
        s["text"] == "every day, hours not listed", s      # plausible, never certain
    bk = {"title": "Breakfast combo", "tags": {"daypart": ["breakfast"]}}
    assert R.time_status(bk, None, at(8))["status"] == "on_now"
    assert R.time_status(bk, None, at(20))["status"] == "other_day"
    # deal_type alone (no tags) is enough to stop a happy hour showing at 8am
    assert R.time_status({"deal_type": "happy_hour"}, None, at(8))["status"] != "on_now"


def test_all_day_uses_opening_hours():
    venue = {"opening_hours": "Mo-Fr 11:00-23:00; Sa,Su 10:00-02:00"}
    deal = {"title": "$2 tacos all day", "days": [1]}
    s = R.time_status(deal, venue, at(8))
    assert s["status"] == "later_today" and "11am" in s["text"], s
    s = R.time_status(deal, venue, at(12))
    assert s["status"] == "on_now" and s["basis"] == "opening" and s["certainty"] == "stated", s
    assert R.time_status(deal, venue, at(23, 30))["status"] == "other_day"
    assert R.time_status({"title": "x"}, {"opening_hours": "24/7"}, at(3))["status"] == "on_now"
    # no hours on the row and no marker = all day (the store contract). Opening hours unknown: the prior for the
    # venue's type, and NOT asserted (round 4: "all day" deals were served "on" at venues that were shut)
    s = R.time_status({"title": "$3 tacos"}, {"opening_hours": "gibberish ?!"}, at(13))
    assert s["status"] == "on_now" and s["text"] == "every day, all day", s
    assert s["minutes"] is None and s["basis"] == "allday" and s["certainty"] == "likely" and s["fit"] < 1.0, s
    s = R.time_status({"title": "$3 tacos"}, {"opening_hours": "gibberish ?!"}, at(3))
    assert s["status"] == "later_today" and s["text"] == "later today, all day", s      # 3am: "today" would be ambiguous
    s = R.time_status({"title": "$3 tacos"}, {"opening_hours": "gibberish ?!"}, at(8))
    assert s["status"] == "later_today" and s["text"] == "today all day", s
    martini = {"title": "$10 martinis all day Monday", "days": [1]}
    assert R.time_status(martini, None, at(8))["status"] == "later_today", "a bar-drinks deal is not on at 8am"
    assert R.time_status(martini, None, at(12))["text"] == "Tue, all day"
    assert R.schedule_text(martini) == "Tue all day"
    # hours the source did not give (ingest's marker): plausible only at plausible hours, and said so
    un = {"title": "x", "tags": {"basis": ["hours_unstated"]}}
    s = R.time_status(un, {"opening_hours": "gibberish ?!"}, at(3))
    assert s["status"] == "later_today" and s["text"] == "every day, hours not listed" and s["fit"] < 0.5, s
    s = R.time_status(un, {"opening_hours": "gibberish ?!"}, at(13))
    assert s["status"] == "on_now" and s["text"] == "every day, hours not listed" and s["minutes"] is None, s
    assert s["certainty"] == "likely"
    # ... unless the deal's own words say "all day": then the schedule and the status agree (never "Mon all day"
    # beside "hours not listed")
    sake = {"title": "50% off all sake, all day", "days": [1], "tags": {"basis": ["hours_unstated"]}}
    assert R.time_status(sake, None, at(13))["text"] == "Tue, all day" and R.schedule_text(sake) == "Tue all day"
    taco = {"title": "Taco Tuesday: $3 tacos", "days": [1], "tags": {"basis": ["hours_unstated"]}}
    assert R.schedule_text(taco) == "Tue, hours not listed"
    assert R.time_status(taco, None, at(13))["text"] == "Tue, hours not listed"
    assert R.opening_spans("Mo-Fr 11:00-23:00; Sa,Su 10:00-02:00", 5) == [(600, 120)]
    assert R.opening_spans("Mo-Su 11:00-14:00,17:00-22:00", 0) == [(660, 840), (1020, 1320)]
    assert R.opening_spans("Mo-Fr 09:00-17:00", 6) == [] and R.opening_spans("whatever", 0) is None
    # one-sided windows. "from 9pm": the end is not known, and is never worded "until close"
    s = R.time_status({"start_time": "21:00"}, venue, at(22))
    assert s["status"] == "on_now" and s["minutes"] is None and s["certainty"] == "likely", s
    assert s["text"] == "started at 9pm, end not listed" and "close" not in s["text"]
    # ... and a 4pm start is not still on at 11:06pm because the venue is open (three hours, not "until close")
    late = {"opening_hours": "Mo-Su 11:00-02:00"}
    assert R.time_status({"start_time": "16:00"}, late, at(17))["status"] == "on_now"
    assert R.time_status({"start_time": "16:00"}, late, at(23, 6))["status"] == "other_day"
    # "until 6pm" starts at opening, but an evening end is not taken to have run since morning
    s = R.time_status({"end_time": "18:00"}, venue, at(14))
    assert s["status"] == "on_now" and s["minutes"] == 240 and s["text"] == "on now until 6pm", s
    assert R.time_status({"end_time": "19:00"}, {"opening_hours": "Mo-Su 08:00-23:00"}, at(9))["status"] == "later_today"
    assert R.time_status({"end_time": "10:30"}, {"opening_hours": "Mo-Su 05:00-23:00"}, at(6))["status"] == "on_now"


def test_a_schedule_stated_only_in_the_deals_own_words_is_used():
    """13 NYC rows said "4-7pm" in the title with only a start (or only an end) stored, and were served "on now
    until close" at 23:06. The text completes the row at serve time; it never overrides a stored value."""
    hh = {"title": "Happy hour 4-7pm: $5 drafts", "start_time": "16:00"}
    assert R.with_text_schedule(hh)["end_time"] == "19:00"
    s = R.time_status(hh, {"opening_hours": "Mo-Su 11:00-02:00"}, at(17))
    assert s["text"] == "on now until 7pm" and s["certainty"] == "stated", s
    assert R.time_status(hh, {"opening_hours": "Mo-Su 11:00-02:00"}, at(23, 6))["status"] == "other_day"
    assert R.schedule_text(hh) == "daily 4-7pm"
    only_end = {"title": "Weekday happy hour 3–6 PM", "end_time": "18:00", "summary": "Half-off drafts."}
    assert R.with_text_schedule(only_end)["start_time"] == "15:00"
    # a stored start that is not the start of the range in the text: the row is left alone
    odd = {"title": "Happy hour 4-7pm", "start_time": "17:00"}
    assert R.with_text_schedule(odd) is odd
    # neither side stored and exactly one range in the words
    none = {"title": "$5 margaritas", "summary": "Offered 5pm to 8pm.", "tags": {"basis": ["hours_unstated"]}}
    assert (R.with_text_schedule(none)["start_time"], R.with_text_schedule(none)["end_time"]) == ("17:00", "20:00")
    two = {"title": "Happy hour 3-6pm and 9pm-close"}
    assert R.with_text_schedule(two) is two, "two ranges: nothing is guessed"
    # days: only for a row ingest marked days_unstated, from day words in the deal's own text
    un = {"title": "$1.25 wings, Monday 5-10pm", "start_time": "17:00", "end_time": "22:00", "tags": {"basis": ["days_unstated"]}}
    assert R.with_text_schedule(un)["days"] == [0] and R.schedule_text(un) == "Mon 5-10pm"
    assert R.time_status(un, None, at(18))["status"] == "other_day", "Tuesday 6pm: not a Monday"
    wk = {"title": "Weekday happy hour", "start_time": "16:00", "end_time": "19:00", "tags": {"basis": ["days_unstated"]}}
    assert R.with_text_schedule(wk)["days"] == [0, 1, 2, 3, 4]
    assert R.text_schedule("every day except Friday 3-6pm") == (None, (), False), "exceptions are never guessed around"
    assert R.text_schedule("sun-dried tomato pizza, $5 for 2-4 people")[0] is None
    assert R.text_schedule("11-2pm lunch")[1] == ((660, 840),) and R.text_schedule("10-2am")[1] == ((1320, 120),)
    assert R.text_schedule("9pm-close $3 shots")[1] == ((1260, None),)


def test_days_unstated_is_never_worded_on_now():
    """Ingest marks basis days_unstated when the source did not say which days: days NULL is then NOT "every day".
    Round 3: such rows were served "likely on now" at #1-#2 and 3 of 11 checked were not on that day. They are now
    status "unconfirmed", never worded "on now" / "today", and always below a deal whose schedule is stated."""
    hh = {"title": "$5 drafts", "start_time": "16:00", "end_time": "19:00"}
    un = {**hh, "tags": {"basis": ["special_price", "days_unstated"]}}
    sure, s = R.time_status(hh, None, at(17)), R.time_status(un, None, at(17))
    assert sure["text"] == "on now until 7pm" and sure["fit"] == 1.0 and sure["certainty"] == "stated"
    assert s["status"] == "unconfirmed" and s["text"] == "4-7pm, days not listed", s
    assert s["certainty"] == "unconfirmed" and s["window"] == "now" and s["minutes"] is None
    assert s["fit"] == R.FIT_UNCONFIRMED < sure["fit"], s
    for h, window in ((15, "now"), (8, "later"), (20, "other")):          # never "starts at", "today", "tomorrow"
        s = R.time_status(un, None, at(h))
        assert s["status"] == "unconfirmed" and s["text"] == "4-7pm, days not listed", s
        assert s["window"] == window and "on now" not in s["text"]
    assert R.time_status(un, None, at(8))["fit"] < R.time_status(un, None, at(17))["fit"]
    assert R.schedule_text(un) == "4-7pm, days not listed" and R.schedule_text(hh) == "daily 4-7pm"
    # an ask about another day: the same words; the day asked about is not a day the source names
    thu = at(17) + timedelta(days=2)
    s = R.time_status(un, None, thu, at(9))["shown"]
    assert s == {"status": "unconfirmed", "minutes": None, "text": "4-7pm, days not listed"}, s
    # one stated end only
    s = R.time_status({"title": "x", "end_time": "18:00", "tags": {"basis": ["days_unstated"]}}, None, at(17))
    assert s["text"] == "until 6pm, days not listed", s
    # days and hours both unstated: one hedge, lower than either alone
    both = {"title": "$5 drafts", "tags": {"basis": ["days_unstated", "hours_unstated"]}}
    s = R.time_status(both, None, at(13))
    assert s["status"] == "unconfirmed" and s["text"] == "days and hours not listed", s
    assert s["fit"] < R.FIT_UNCONFIRMED and s["minutes"] is None
    assert R.schedule_text(both) is None
    # the marker on a row that does carry days is ignored (the row wins)
    s = R.time_status({**hh, "days": [1], "tags": {"basis": ["days_unstated"]}}, None, at(17))
    assert s["text"] == "on now until 7pm" and s["fit"] == 1.0, s
    # ranking: a deal with a stated schedule that is on now outranks it within a 20-minute walk, even a weaker one
    # farther away; (2026-12-14) beyond that walk it does not: the days-not-listed deal next door comes first
    mk = lambda d, i, dist: {**d, "deal_id": i, "venue": {"venue_id": i, "name": f"Bar {i}", "distance_m": dist},  # noqa: E731
                             "trust": "confirmed"}
    rows = R.rank([mk({**un, "title": "$2 drafts, $1 oysters"}, "u", 50),
                   mk({**hh, "title": "$7 drafts", "tags": {"basis": ["special_price"]}}, "s", 1500)], {"now": at(17)})
    assert [r["deal_id"] for r in rows] == ["s", "u"], [(r["deal_id"], r["score"]) for r in rows]
    assert rows[1]["rank_tier"] == R.TIER_NOW and rows[1]["when"]["status"] == "unconfirmed"
    assert rows[1]["when"]["hedged"] is True and rows[1]["why"]["time_fit"] == 0.5, rows[1]["when"]
    assert "hedged" not in rows[0]["when"]
    rows = R.rank([mk({**un, "title": "$2 drafts, $1 oysters"}, "u", 50),
                   mk({**hh, "title": "$7 drafts", "tags": {"basis": ["special_price"]}}, "s", 2500)], {"now": at(17)})
    assert [r["deal_id"] for r in rows] == ["u", "s"], [(r["deal_id"], r["score"]) for r in rows]
    rows = R.rank([mk({**un, "title": "$2 drafts, $1 oysters"}, "u", 2000),
                   mk({**hh, "title": "$7 drafts", "tags": {"basis": ["special_price"]}}, "s", 2500)], {"now": at(17)})
    assert [r["deal_id"] for r in rows] == ["s", "u"] and rows[1]["rank_tier"] == R.TIER_UNCONFIRMED, \
        "beyond the walk it waits below every deal that is on"
    # when its hours are not now, it waits with the other-day deals
    rows = R.rank([mk(un, "u", 50)], {"now": at(21)})
    assert rows[0]["rank_tier"] == R.TIER_OTHER_DAY and rows[0]["when"]["status"] == "unconfirmed"


def test_conditional_and_restricted_audience_deals_sit_in_the_lowest_tier():
    """Round 3: gate `conditional` ("game day", "Sunday service industry") reached #1. They now show their condition
    and rank below everything that is certain: on now, later today, value menus and other days."""
    game = D(1, "$4 drafts during Padres games", dist=50)
    sin = D(2, "Half off everything for service industry night", dist=60)
    gated = D(3, "$3 drafts", dist=70, tags={"gate": ["conditional"]}, summary="$3 drafts. Condition: only when the Giants win.")
    student = D(4, "$2 slices", dist=80, tags={"gate": ["student"]})
    audience = D(5, "$2 tacos", dist=90, tags={"audience": ["hotel_guests"]})        # a tag dim ingest may add
    weak_far = D(6, "$9 wine", dist=1500)
    tomorrow = D(7, "$5 tacos", dist=100, days=[2])
    out = R.rank([game, sin, gated, student, audience, weak_far], {**CTX, "limit": 25})
    assert out[0]["deal_id"] == weak_far["deal_id"] and len(out) == 5, [d["title"] for d in out]
    # with another day's deal known, the first page stops before them: they are the last ordinary tier
    assert len(R.rank([game, sin, weak_far, tomorrow], {**CTX, "limit": 25})) == 1
    cond = R.rank_all([game, sin, gated, student, audience, weak_far], {**CTX, "paging": True})["deals"][1:]
    assert len(cond) == 5 and all(d["rank_tier"] == R.TIER_CONDITIONAL and d["when"]["status"] == "conditional" for d in cond)
    assert R.TIER_CONDITIONAL > R.TIER_OTHER_DAY > R.TIER_LATER > R.TIER_NOW
    words = {d["deal_id"]: d["when"]["text"] for d in cond}
    assert words[game["deal_id"]] == "only during Padres games"
    assert "service-industry workers only" in words[sin["deal_id"]], words[sin["deal_id"]]
    assert words[student["deal_id"]] == "students only" and words[audience["deal_id"]] == "for hotel guests only"
    assert words[gated["deal_id"]] == "only when the Giants win", words[gated["deal_id"]]
    # (2026-12-14) the gate alone, with no condition in words, is fine print: the row keeps its ordinary tier
    plain = D(9, "$3 drafts", dist=70, tags={"gate": ["conditional"]}, summary="$3 drafts (bar area only; plus tax)")
    assert R.condition_of(plain) is None
    assert R.rank_all([plain], {**CTX, "paging": True})["deals"][0]["rank_tier"] in (R.TIER_NOW_NEAR, R.TIER_NOW)
    assert all(d["when"]["hedged"] and d["when"]["condition"] for d in cond)
    assert R.condition_of(audience) == "for hotel guests only"
    assert R.condition_of(D(8, "$5 drafts", tags={"gate": ["dine_in", "some_new_gate"]})) is None, "unknown gates are ignored"
    # another day's deal goes above them once the page is being walked (paging runs every tier in order)
    r = R.rank_all([game, tomorrow, weak_far], {**CTX, "paging": True})
    assert [d["rank_tier"] for d in r["deals"]] == [R.TIER_NOW, R.TIER_OTHER_DAY, R.TIER_CONDITIONAL]


def test_hours_unstated_is_never_all_day():
    """Ingest marks basis hours_unstated when the source gave no hours: then the venue's opening hours are only a
    bound, not the deal's window. In the live graph all 377 such rows have no start and no end; 246 name days."""
    venue = {"opening_hours": "Mo-Fr 11:00-23:00; Sa,Su 10:00-02:00"}
    plain = {"title": "$2 tacos", "days": [1]}
    un = {**plain, "tags": {"basis": ["special_price", "hours_unstated"]}}
    s = R.time_status(plain, venue, at(12))
    assert s["basis"] == "opening" and s["text"] == "on now until 11pm" and s["fit"] == 1.0, s   # the stored close
    s = R.time_status(un, venue, at(12))
    assert s["status"] == "on_now" and s["text"] == "Tue, hours not listed", s
    assert s["basis"] == "assumed_open" and s["fit"] == R.FIT_ASSUMED_ON and s["minutes"] is None, s
    s = R.time_status(un, venue, at(8))                      # before opening: no "today from open at 11am"
    assert s["status"] == "later_today" and s["text"] == "Tue, hours not listed", s
    s = R.time_status(un, venue, at(23, 30))                 # closed: not on; next Tuesday, and no "all day"
    assert s["status"] == "other_day" and s["text"].endswith(", hours not listed") and "all day" not in s["text"], s
    assert R.time_status(un, {"opening_hours": "24/7"}, at(3))["text"] == "Tue, hours not listed"
    assert R.schedule_text(un) == "Tue, hours not listed" and R.schedule_text(plain) == "Tue all day"
    s = R.time_status(un, venue, at(12) + timedelta(days=7), at(9))["shown"]     # asked about next Tuesday noon
    assert s["status"] == "on_then" and s["text"] == "Tue, hours not listed" and "all day" not in s["text"], s
    # with no opening hours it was already the "hours not listed" path
    assert R.time_status(un, None, at(13))["text"] == "Tue, hours not listed"
    # the marker on a row that does carry hours is ignored (the row wins)
    s = R.time_status({**un, "start_time": "16:00", "end_time": "19:00"}, venue, at(17))
    assert s["basis"] == "stated" and s["text"] == "on now until 7pm", s
    # a daypart still cuts the opening hours down: an hour-less dinner deal is not "likely on" at noon
    din = {**un, "tags": {"basis": ["hours_unstated"], "daypart": ["dinner"]}}
    assert R.time_status(din, venue, at(12))["status"] == "later_today"
    assert R.time_status(din, venue, at(18))["text"] == "Tue, hours not listed"


def test_opening_hours_past_midnight_the_osm_way():
    """OSM writes a 2am close as 26:00. 274 venues did, and each one crashed every request near it."""
    assert R.opening_spans("Mo-Su 11:00-26:00", 0) == [(660, 120)]
    assert R.opening_spans("Fr-Sa 10:30-25:00; Su-Th 10:30-23:00", 4) == [(630, 60)]
    assert R.opening_spans("Fr-Sa 10:30-25:00; Su-Th 10:30-23:00", 0) == [(630, 1380)]
    assert R.opening_spans("Mo-Su 17:00+", 2) == [(1020, 1260)], "open-ended: four hours assumed"
    for junk in ("Mo-Su 11:00-99:00", "25:99-26:00", "Mo-Xx 10:00-12:00", "sunrise-sunset", "", None, 17, "Mo-Su 11:00-"):
        assert R.opening_spans(junk, 0) is None, junk
    venue = {"opening_hours": "Mo-Su 11:00-26:00"}
    deal = {"title": "$3 tacos all day", "days": [1]}
    wed = TUE + timedelta(days=1)
    # 1:30am Wednesday: the venue is open (Tuesday's night), but a deal named for Tuesday ended with Tuesday
    # (round 4: "Mon all day" served as on at Tue 00:24 and 01:24)
    assert R.time_status(deal, venue, at(23, 30))["text"] == "ends in 30 min"
    assert R.time_status(deal, venue, at(1, 30, day=wed))["status"] == "other_day"
    daily = {"title": "$3 tacos all day"}                            # every day: the night runs on to the close
    s = R.time_status(daily, venue, at(1, 30, day=wed))
    assert s["status"] == "on_now" and s["minutes"] == 30 and s["text"] == "ends in 30 min", s
    assert R.time_status(daily, venue, at(2, 30, day=wed))["status"] == "later_today", "closed at 2am"
    # nothing is "on" after the venue closed, and an hour-less happy hour is not "on" at 8:30pm
    hh = {"title": "Happy hour", "deal_type": "happy_hour"}
    bar = {"opening_hours": "Mo-Su 12:00-23:30"}
    assert R.time_status(hh, bar, at(1, 33))["status"] != "on_now"
    s = R.time_status(hh, bar, at(20, 24))
    assert s["status"] == "other_day" and s["text"] == "every day, hours not listed", s
    assert R.time_status(hh, bar, at(16))["text"] == "every day, hours not listed"
    assert R.time_status(hh, None, at(20, 24))["status"] == "other_day", "no opening hours: only inside its daypart"


def test_wording_is_one_style_and_never_invents_hours():
    v24 = {"opening_hours": "24/7"}
    s = R.time_status({"title": "$4 breakfast meal", "end_time": "10:30"}, v24, at(22))
    assert s["text"] == "tomorrow until 10:30am", s                   # was "today midnight-10:30am"
    s = R.time_status({"title": "$4 breakfast meal", "end_time": "10:30"}, v24, at(2))
    assert s["status"] == "on_now" and s["text"] == "on now until 10:30am", s
    s = R.time_status({"title": "x", "days": [2]}, {"opening_hours": "Mo-Su 11:00-23:00"}, at(12))
    assert s["text"] == "tomorrow from 11am (when it opens)", s       # one style: "<day> <hours>"; the opening time is said
    s = R.time_status({"title": "x", "start_time": "21:00", "days": [1]}, None, at(12))
    assert s["text"] == "today from 9pm", s                           # no end stated: none invented
    s = R.time_status({"title": "Lunch special", "tags": {"daypart": ["lunch"]}, "days": [0]}, None, at(12))
    # (2026-11-20) a title naming its meal says the meal's hours, not a bare "hours not listed"
    assert s["text"] == "Mon, lunch hours" and s["minutes"] is None, s   # was "Nov 16 around lunchtime, hours not listed"


def test_conditional_deals_are_never_plain_on_now():
    for title in ("Padres home game days: $4 beers, $6 house wine", "$5 drafts during Seahawks games",
                  "Free espresso martini with a same-evening Broadway ticket", "$2 hot dogs when the Mets win"):
        assert R.condition_of({"title": title}), title
    # (2026-12-14) the gate with a condition in words is one; the gate alone (fine print) is not
    assert R.condition_of({"title": "$5 drafts and $7 wine", "summary": "Condition: only on race days.",
                           "tags": {"gate": ["conditional"]}}) == "only on race days"
    assert R.condition_of({"title": "$5 drafts and $7 wine", "tags": {"gate": ["conditional"]}}) is None
    for title in ("$5 drafts", "Happy hour 4-7pm", "$10 off your check when you show a valet ticket",
                  "Wednesday trivia: $5 select beers"):
        assert R.condition_of({"title": title}) is None, title
    game = D(1, "Padres home game days: $4 beers, $6 house wine", start_time=None, end_time=None)
    plain = D(2, "$6 drafts")
    weak = D(3, "Happy hour")
    out = R.rank([game, plain, weak], CTX)
    assert [d["deal_id"][-1] for d in out] == ["2", "3", "1"], "ranked after every deal that is simply on"
    g = out[-1]
    assert g["when"]["status"] == "conditional" and g["when"]["text"] == "only on Padres home game days", g["when"]
    assert g["when"]["condition"] == "Padres home game days" and g["rank_tier"] == R.TIER_CONDITIONAL
    assert g["why"]["time_fit"] <= R.FIT_CONDITIONAL


def test_valid_dates():
    d = {**HH, "valid_from": "2026-11-12", "valid_to": "2026-11-13"}
    s = R.time_status(d, None, at(17))                       # Tuesday; starts Thursday
    assert s["status"] == "other_day" and s["text"].startswith("Thu"), s
    assert R.time_status({**HH, "valid_to": "2026-11-09"}, None, at(17)) is None        # ended yesterday
    assert R.time_status({**HH, "valid_to": "2026-11-10"}, None, at(17))["status"] == "on_now"
    assert R.time_status({**HH, "valid_to": "2026-11-10"}, None, at(20)) is None        # last window is over
    assert R.time_status({**HH, "days": "[0,1,2,3,4]"}, None, at(17))["status"] == "on_now"   # days as a JSON string
    assert R.time_status({**HH, "start_time": "4pm", "end_time": "1900"}, None, at(17))["status"] == "on_now"


def test_time_zones_only_wall_clock_matters():
    """The same instant is 5pm in Denver and 5pm in Phoenix in winter, but an hour apart in summer (Phoenix has no
    DST): the window is judged on the venue's wall clock."""
    for zone, hour, expect in (("America/Denver", 17, "on_now"), ("America/Phoenix", 16, "on_now")):
        t = datetime(2026, 7, 14, 23, 0, tzinfo=ZoneInfo("UTC")).astimezone(ZoneInfo(zone))
        assert t.hour == hour, (zone, t)
        assert R.time_status(HH, None, t)["status"] == expect
    t = datetime(2026, 7, 14, 22, 30, tzinfo=ZoneInfo("UTC"))
    assert R.time_status(HH, None, t.astimezone(ZoneInfo("America/Phoenix")))["status"] == "starts_soon"   # 3:30pm
    assert R.time_status(HH, None, t.astimezone(ZoneInfo("America/Denver")))["status"] == "on_now"        # 4:30pm


# ------------------------------------------------------------------ factors

def test_factors():
    assert R.distance_factor(0) == 1.0 and R.distance_factor(400) == 0.5 and R.distance_factor(800) == 0.2
    assert R.distance_factor(100) > 0.9 > R.distance_factor(200) > R.distance_factor(400) > R.distance_factor(1600) \
        > R.distance_factor(5000) > 0
    # inside walking range distance spans 5x: more than value does among real deals (0.3 .. 0.9)
    assert R.distance_factor(0) / R.distance_factor(R.WALKABLE_M) == 5.0
    assert R.distance_factor(250, chain=True) == 0.5 and R.distance_factor(800, chain=True) < 0.1
    assert R.walk_min(400) == 5 and R.walk_min(10) == 1
    now = datetime(2026, 11, 10, 12, 0, tzinfo=NY)
    iso = lambda days: (now - timedelta(days=days)).isoformat()  # noqa: E731
    assert R.freshness_factor({"last_checked": iso(1)}, now) == 1.0
    assert R.freshness_factor({"last_checked": iso(30)}, now) == 0.6
    assert R.freshness_factor({"last_checked": iso(400)}, now) == 0.4
    assert R.freshness_factor({"scope": "brand", "last_checked": iso(7)}, now) == 0.6
    assert R.freshness_factor({"last_checked": iso(1), "last_confirmed": iso(60)}, now) < 1.0   # confirmation age wins
    assert R.freshness_factor({}, now) == 0.5
    assert R.novelty_factor(None, now) == 1.0
    just = {"n": 1, "last_shown": now.isoformat()}
    assert R.novelty_factor(just, now) == 0.35
    assert R.novelty_factor({"n": 3, "last_shown": now.isoformat()}, now) < R.novelty_factor(just, now)
    assert R.novelty_factor({"n": 1, "last_shown": iso(1.5)}, now) > 0.6            # recovering
    assert R.novelty_factor({"n": 5, "last_shown": iso(4)}, now) == 1.0             # fully recovered after 72 h
    assert R.novelty_factor({"n": 50, "last_shown": now.isoformat()}, now) == 0.15


def test_proximity_tiers_on_now_and_walkable_first():
    """Round 3: deals 150 m away surfaced on page 10; a Harlem #1 at 1.5 km outranked one at 788 m. Among deals
    that are on now on a stated schedule and state terms, the walkable ones are their own tier and distance
    dominates inside it."""
    great_far = D(1, "$1 oysters, $3 drafts", dist=1500)
    good_edge = D(2, "$5 drafts and $3 tacos", dist=788)
    ok_near = D(3, "$6 drafts, $9 cocktails", dist=150)
    later = D(4, "$1 oysters, $3 drafts", dist=40, start_time="21:00", end_time="23:00")
    other = D(5, "$1 oysters, $3 drafts", dist=30, days=[5])
    out = R.rank([great_far, good_edge, ok_near, later, other], {**CTX, "limit": 25})
    assert [d["deal_id"] for d in out] == [x["deal_id"] for x in (ok_near, good_edge, great_far, later)], \
        [(d["title"], d["rank_tier"], d["score"]) for d in out]
    assert [d["rank_tier"] for d in out] == [R.TIER_NOW_NEAR, R.TIER_NOW_NEAR, R.TIER_NOW, R.TIER_LATER]
    # inside walking range a deal has to be about twice as good to make up 350 m
    a, b = D(6, "$6 drafts, $9 cocktails", dist=150), D(7, "$1 oysters, $3 drafts", dist=500)
    assert a["value"] * 2 < b["value"] * 1.05 or R.rank([a, b], CTX)[0]["deal_id"] == a["deal_id"]
    near_weak, far_twice = D(8, "$6 drafts", dist=120), D(9, "$3 drafts", dist=700)
    assert R.rank([near_weak, far_twice], CTX)[0]["deal_id"] == near_weak["deal_id"]
    # tier 1 is only for deals the owner's page backs, on a stated schedule, with terms
    reported = D(10, "$3 drafts", dist=50, trust="reported")
    likely = D(11, "Taco Tuesday: $2 tacos", dist=50, start_time=None, end_time=None, days=[1], tags={"basis": ["hours_unstated"]})
    bare = D(12, "Happy hour", dist=50)
    sure = D(13, "$5 drafts", dist=780)
    out = R.rank([reported, likely, bare, sure], CTX)
    assert out[0]["deal_id"] == sure["deal_id"] and out[0]["rank_tier"] == R.TIER_NOW_NEAR
    assert all(d["rank_tier"] == R.TIER_NOW for d in out[1:]) and out[-1]["deal_id"] == bare["deal_id"]
    assert out[-1]["terms"] is False and out[-1]["why"]["below"] == "deals that state terms"


def test_rows_without_terms_rank_below_everything_with_terms():
    """Round 3, Toronto: 6+ of 17 rows were a bare "Happy hour" with no price and no terms, above priced deals."""
    bare = [D(i, t, dist=50) for i, t in ((1, "Happy hour"), (2, "Monday pizza night and Tuesday pasta night (no prices listed)"),
                                         (3, "Discounted craft cocktails and cold beer"))]
    fee = D(4, "$0 delivery fee on orders over $10", dist=40, start_time=None, end_time=None)
    tagged = D(5, "$5 drafts", dist=60, tags={"quality": ["no_terms"]})              # a marker ingest may add
    priced = [D(10, "$7 drafts", dist=1400), D(11, "10% off food", dist=1200)]
    assert not any(R.has_terms(d) for d in bare + [tagged]) and all(R.has_terms(d) for d in priced)
    out = R.rank(bare + [fee, tagged] + priced, {**CTX, "limit": 25})
    ids = [d["deal_id"] for d in out]
    assert set(ids[:2]) == {d["deal_id"] for d in priced}, [d["title"] for d in out]
    assert all(d["terms"] is False for d in out[2:]) and all(d["terms"] for d in out[:2])
    scores = [d["score"] for d in out]
    assert scores == sorted(scores, reverse=True), "the served score never rises down the list"


def D(i, title, venue=None, dist=300, brand=None, tags=None, venue_extra=None, **kw):
    # brand: a branch of that chain (search's map read sets `branch_of` by chain_offers.is_branch in production)
    v = {"venue_id": venue or f"node/{i}", "name": f"Venue {venue or i}", "distance_m": dist, "brand_key": brand,
         "branch_of": brand, **(venue_extra or {})}
    d = {"deal_id": f"{i:016x}", "scope": "venue", "title": title, "trust": "confirmed", "status": "active",
         "last_checked": datetime(2026, 11, 9, 12, 0, tzinfo=NY).isoformat(), "start_time": "16:00", "end_time": "19:00",
         "venue": v, "tags": tags or {}}
    d.update(kw)
    d["value"] = R.value_of({**d, "gates": (tags or {}).get("gate")})
    return d


CTX = {"now": datetime(2026, 11, 10, 17, 0, tzinfo=NY)}


def test_rank_quality_beats_vague_and_explains():
    out = R.rank([D(1, "$1 off all drinks"), D(2, "$1 oysters"), D(3, "Happy hour: drink specials")], CTX)
    assert [d["title"] for d in out] == ["$1 oysters", "$1 off all drinks", "Happy hour: drink specials"], out
    w = out[0]["why"]
    assert set(w) == {"value", "trust", "freshness", "time_fit", "distance", "intent_fit", "novelty"}
    assert all(0 <= x <= 1 for x in w.values())
    prod = 1.0
    for x in w.values():
        prod *= x
    assert abs(out[0]["score"] - prod) < 0.01
    assert out[0]["when"] == {"text": "on now until 7pm", "status": "on_now", "minutes": 120, "schedule": "daily 4-7pm"}


def test_rank_trust_distance_time():
    a = R.rank([D(1, "$5 drafts", trust="reported"), D(2, "$5 drafts")], CTX)
    assert a[0]["deal_id"].endswith("2") and a[0]["why"]["trust"] == 1.0 and a[1]["why"]["trust"] == 0.78
    # (H2, 2026-11-17) no "listed" tier: a deal our fetch could not check on the venue's page is not stored at all
    listed = D(3, "$5 drafts", trust="reported", evidence=[{"kind": "venue_site", "page_confirmed": 0}])
    assert R.trust_kind(listed) == "reported" and set(R.TRUST_FACTOR) == {"confirmed", "corroborated", "reported"}
    assert R.TRUST_FACTOR["reported"] < R.TRUST_FACTOR["corroborated"] < 1.0
    assert R.trust_kind(D(5, "x", evidence=[{"kind": "venue_site", "page_confirmed": 0}])) == "confirmed"
    b = R.rank([D(1, "$5 drafts", dist=1500), D(2, "$5 drafts", dist=200)], CTX)
    assert b[0]["deal_id"].endswith("2")
    # distance is never a hard sort key: a much better deal further away still wins
    c = R.rank([D(1, "Happy hour", dist=50), D(2, "$1 oysters", dist=1200)], CTX)
    assert c[0]["title"] == "$1 oysters"
    d = R.rank([D(1, "$5 drafts", start_time="20:00", end_time="22:00"), D(2, "$5 drafts")], CTX)
    assert d[0]["deal_id"].endswith("2") and d[1]["when"]["status"] == "later_today"
    e = R.rank([D(1, "$5 drafts", status="expired"), D(2, "$5 drafts", valid_to="2026-11-01")], CTX)
    assert e == []


def test_rank_one_per_venue_one_per_brand():
    deals = [D(1, "$1 oysters", venue="a"), D(2, "$5 drafts", venue="a"), D(3, "$2 tacos", venue="a"),
             D(4, "$6 margaritas", venue="b"),
             D(5, "$3 footlong", venue="s1", brand="subway"), D(6, "BOGO footlong", venue="s2", brand="subway"),
             D(7, "Free cookie", venue="s3", brand="subway", scope="brand", brand_key="subway")]
    out = R.rank(deals, CTX)
    venues = [d["venue"]["venue_id"] for d in out]
    assert len(venues) == len(set(venues)) == 3, venues
    assert sum(1 for d in out if d["venue"].get("brand_key") == "subway") == 1, "one per brand"
    assert out[0]["title"] == "$1 oysters"       # the venue's best deal represents it


def test_rank_category_cap():
    """Variety is a factor folded into the score, not a reordering: the order always follows `score`."""
    drinks = [D(i, "$4 drafts", tags={"category": ["drinks"]}) for i in range(1, 9)]
    food = [D(20 + i, "$3 burgers", tags={"category": ["food"]}, days=[1]) for i in range(1, 9)]
    out = R.rank(drinks + food, {**CTX, "limit": 8})
    cats = [d["categories"][0] for d in out]
    assert 3 <= cats.count("drinks") <= 5 and cats.count("food") >= 3, cats           # neither kind takes the list
    scores = [d["score"] for d in out]
    assert scores == sorted(scores, reverse=True), scores
    assert any("variety" in d["why"] for d in out)
    asked = R.rank(drinks + food, {**CTX, "limit": 6, "intent": {"categories": ["drinks"]}})
    assert [d["categories"][0] for d in asked].count("drinks") == 6                   # asked for drinks: all drinks
    assert not any("variety" in d["why"] for d in asked)
    only = R.rank(drinks, {**CTX, "limit": 6})
    assert len(only) == 6, "variety must not leave the list short"


def test_rank_exclude_and_seen():
    deals = [D(1, "$1 oysters"), D(2, "$5 drafts"), D(3, "$2 tacos")]
    full = R.rank(deals, CTX)
    top = full[0]["deal_id"]
    assert top not in [d["deal_id"] for d in R.rank(deals, {**CTX, "exclude": [top]})]
    assert top not in [d["deal_id"] for d in R.rank(deals, {**CTX, "exclude": [top[:8]]})], "8-char prefix"
    assert len(R.rank(deals, {**CTX, "exclude": [top[:4]]})) == 3, "too-short prefixes are ignored"
    seen = {top: {"n": 3, "last_shown": CTX["now"].isoformat()}}
    again = R.rank(deals, {**CTX, "seen": seen})
    assert again[0]["deal_id"] != top and again[-1]["deal_id"] == top and again[-1]["why"]["novelty"] < 0.3
    old = {top: {"n": 3, "last_shown": (CTX["now"] - timedelta(days=5)).isoformat()}}
    assert R.rank(deals, {**CTX, "seen": old})[0]["deal_id"] == top, "novelty recovers"


def test_rank_intent():
    deals = [D(1, "$1 oysters", tags={"item": ["oysters"], "category": ["food"]}),
             D(2, "$3 tacos", tags={"item": ["tacos"], "cuisine": ["mexican"], "category": ["food"]}),
             D(3, "$5 drafts", tags={"item": ["beer"], "category": ["drinks"]}),
             D(4, "$9 margaritas and $14 burritos", tags={"category": ["drinks", "food"]})]
    out = R.rank(deals, {**CTX, "intent": {"items": ["taco"]}})
    assert [d["title"] for d in out] == ["$3 tacos"], "asked for tacos and tacos exist: only tacos"
    out, also = R.rank_split(deals, {**CTX, "intent": {"items": ["sushi"]}})
    assert out == [], "nothing matches: `deals` is empty, never padded with other things"
    assert 1 <= len(also) <= 3 and not any(d["intent_matched"] for d in also) and also[0]["why"]["intent_fit"] == 0.3
    out = R.rank(deals, {**CTX, "intent": {"cuisines": ["mexican"]}})
    assert out[0]["title"] == "$3 tacos"
    out = R.rank(deals, {**CTX, "intent": {"items": ["burrito"]}})
    assert out[0]["title"].endswith("burritos"), "items are matched in titles too"
    out, also = R.rank_split(deals, {**CTX, "intent": {"categories": ["drinks"]}})
    assert [d["title"] for d in out] == ["$5 drafts", "$9 margaritas and $14 burritos"], [d["title"] for d in out]
    assert {d["title"] for d in also} == {"$1 oysters", "$3 tacos"} and also[0]["why"]["intent_fit"] == 0.35
    out, also = R.rank_split(deals, {**CTX, "intent": {"max_price": 2}})
    assert [d["title"] for d in out] == ["$1 oysters"] and out[0]["why"]["intent_fit"] == 1.0
    assert also and all(d["why"]["intent_fit"] == 0.2 for d in also), "over the price cap: not a match"
    hh = [D(1, "$5 drafts", tags={"daypart": ["happy_hour"]}),
          D(2, "$5 drafts", start_time="20:00", end_time="23:00", tags={"daypart": ["dinner"]})]
    out, also = R.rank_split(hh, {**CTX, "intent": {"dayparts": ["happy_hour"], "daypart_source": "text"}})
    assert [d["deal_id"][-1] for d in out] == ["1"], "8-11pm is not happy hour"
    out, also = R.rank_split(hh, {**CTX, "intent": {"dayparts": ["happy_hour"], "daypart_source": "clock"}})
    assert len(out) == 2 and also == [], "the daypart the clock implies never filters"
    assert out[0]["deal_id"].endswith("1") and out[0]["why"]["intent_fit"] == 1.0 and out[1]["why"]["intent_fit"] == 0.85, \
        "... it boosts"


def test_item_asks_match_the_deals_own_words_only():
    """sushi -> Taco Bell value menu, burger -> Wendy's chili, pizza -> game-day beers: all came from trusting stored
    tags, the venue's cuisine or its name. An item ask is matched on the deal's title and item names only."""
    taco_bell = D(1, "Luxe Value Menu items at $3 or less", brand="taco_bell", scope="brand",
                  tags={"item": ["sushi", "taco"], "cuisine": ["sushi"]})
    taco_bell["venue"]["name"] = "Taco Bell"
    wendys = D(2, "Free small chili with $5 purchase", brand="wendys", scope="brand", tags={"item": ["burger"]})
    wendys["venue"].update(name="Wendy's", cuisine="burger")
    beers = D(3, "$4 beers, $6 house wine", tags={"item": ["pizza"]})
    roll = D(4, "$5 hand rolls and $6 Sapporo")
    q = lambda **i: [d["deal_id"][-1] for d in R.rank([taco_bell, wendys, beers, roll], {**CTX, "intent": i})]   # noqa: E731
    assert q(items=["sushi"]) == ["4"] and q(items=["taco"]) == [] and q(items=["burger"]) == [] and q(items=["pizza"]) == []
    assert q(items=["beer"]) == ["3", "4"], "synonyms and brands count: Sapporo is a beer"
    # a cuisine is a property of the venue, so the venue's cuisine does count for a cuisine ask
    cantina = D(8, "$5 house margaritas")
    cantina["venue"]["cuisine"] = "mexican;tex-mex"
    assert [d["deal_id"][-1] for d in R.rank([cantina, beers], {**CTX, "intent": {"cuisines": ["mexican"]}})] == ["8"]
    martini = D(5, "$10 espresso martinis", tags={"category": ["coffee", "drinks"], "item": ["coffee"]})
    latte = D(6, "$3 lattes before noon", start_time="07:00", end_time="18:00")
    got = [d["deal_id"][-1] for d in R.rank([martini, latte], {**CTX, "intent": {"items": ["coffee"]}})]
    assert got == ["6"], "an espresso martini is not coffee"
    meal = D(7, "$8 Quarter Pounder meal with medium fries and a drink", scope="brand", brand="mcd",
             items=[{"name": "Quarter Pounder with Cheese meal with medium fries and a drink", "price": 8}])
    assert R.rank([meal, roll], {**CTX, "intent": {"categories": ["drinks"]}})[0]["deal_id"][-1] == "4"
    assert "7" not in [d["deal_id"][-1] for d in R.rank([meal], {**CTX, "intent": {"categories": ["drinks"]}})], \
        "'a meal and a drink' is not a drinks deal"


def test_price_cap_is_a_hard_filter_on_the_asked_items_price():
    cheap = D(1, "$2 drafts and $9 burgers", items=[{"name": "draft beer", "price": 2}, {"name": "burger", "price": 9}])
    five = D(2, "$5 beer and a shot", items=[{"name": "beer", "price": 5}])
    off = D(3, "$2 off all draft beer")                                   # a discount is not a price
    wine = D(4, "$2 wine, $7 craft beer", items=[{"name": "house wine", "price": 2}, {"name": "craft beer", "price": 7}])
    spend = D(5, "$1 tacos with a $15 purchase", items=[{"name": "taco", "price": 1}], tags={"gate": ["min_spend"]})
    ask = lambda **i: R.rank_all([cheap, five, off, wine, spend], {**CTX, "intent": i})      # noqa: E731
    r = ask(items=["beer"], max_price=3)
    assert [d["deal_id"][-1] for d in r["deals"]] == ["1"], "only a beer priced at $3 or less; the $2 wine does not count"
    assert (r["also"][0]["deal_id"][-1], r["also"][0]["note"]) == ("3", "price not listed"), "first in `also`, flagged"
    r = ask(items=["beer"], max_price=5)
    assert sorted(d["deal_id"][-1] for d in r["deals"]) == ["1", "2"]
    r = ask(items=["taco"], max_price=6)
    assert r["deals"] == [], "a $1 taco that needs a $15 purchase costs $15"
    r = ask(dayparts=["dinner"], daypart_source="text", max_price=6)
    assert [d["deal_id"][-1] for d in r["deals"]] == [], "'dinner under $6' needs something to EAT at $6 or less"
    r = ask(categories=["drinks"], max_price=2)
    assert sorted(d["deal_id"][-1] for d in r["deals"]) == ["1", "4"]


def test_signup_rewards_never_answer_an_item_ask_unless_nothing_else_does():
    signup = D(1, "Free taco for new Rewards sign-ups", scope="brand", brand="tb")
    real = D(2, "$3 tacos", days=[1])
    r = R.rank_all([signup, real], {**CTX, "intent": {"items": ["taco"]}})
    assert [d["deal_id"][-1] for d in r["deals"]] == ["2"]
    r = R.rank_all([signup], {**CTX, "intent": {"items": ["taco"]}})
    assert [(d["deal_id"][-1], d["note"], d["rank_tier"]) for d in r["deals"]] == [("1", "new members only", R.TIER_SIGNUP)]
    assert R.is_signup({"title": "$5 off an order of $10+ as an SG Rewards welcome reward"})
    assert not R.is_signup({"title": "$5 drafts"})


def test_rank_other_day_held_back_when_about_now():
    today = [D(i, "$5 drafts") for i in (1, 2, 3)]
    sat = D(9, "$1 oysters", days=[5])
    out = R.rank(today + [sat], CTX)
    assert sat["deal_id"] not in [d["deal_id"] for d in out], "another day's deal is not an answer about now"
    out = R.rank([today[0], sat], CTX)
    assert [d["when"]["status"] for d in out] == ["on_now"], "not even to fill a short list"
    out = R.rank([sat], CTX)
    assert [d["when"]["status"] for d in out] == ["other_day"] and out[0]["when"]["text"] == "Sat 4-7pm", \
        "only when nothing else exists, and then labelled"
    # an ask about Saturday 5pm: statuses are judged AT Saturday 5pm. Saturday's deal is on then; weekday ones are not
    sat5 = CTX["now"] + timedelta(days=4)
    wk = [D(i, "$5 drafts", days=[0, 1, 2, 3, 4]) for i in (1, 2, 3)]
    out = R.rank(wk + [sat], {"now": sat5, "ref_now": CTX["now"]})
    assert [d["deal_id"] for d in out] == [sat["deal_id"]] and out[0]["when"]["text"] == "on then, Sat 4-7pm"
    assert out[0]["at_status"] == "on_now" and out[0]["when"]["status"] == "on_then", "on then; never 'on now'"
    assert out[0]["rank_tier"] == R.TIER_NOW_NEAR and out[0]["why"]["time_fit"] == 1.0


def test_rank_tiers_now_then_later_then_standing():
    """A 'right now' ask: on now and starting soon first, however good the later ones are; later today only fills a
    list shorter than TODAY_TO; a standing value menu never leads unless nothing else exists."""
    now = [D(1, "$2 off drafts"), D(2, "$1 off wine")]                                  # weak, but on now
    soon = D(3, "$6 margaritas", start_time="18:00", end_time="20:00")
    later = [D(10 + i, "$1 oysters", start_time="21:00", end_time="23:00") for i in range(9)]   # great, 4 hours away
    out = R.rank(now + [soon] + later, {**CTX, "limit": 25})
    # (review of #79) inside a tier what is on comes before what starts soon (rank.ON_NOW_FIRST): the $1-off-wine row
    # on now (tier 1) now leads the $6 margaritas starting at 6pm (tier 1); the weak $2-off drafts stay in tier 2.
    # Before: starts_soon, on_now, on_now (by score)
    assert [d["at_status"] for d in out] == ["on_now", "starts_soon", "on_now"] + ["later_today"] * 7, \
        [d["at_status"] for d in out]
    assert [d["rank_tier"] for d in out[:3]] == [R.TIER_NOW_NEAR, R.TIER_NOW_NEAR, R.TIER_NOW], \
        [d["rank_tier"] for d in out[:3]]
    assert len(out) == R.TODAY_TO, "later-today deals fill a whole answer, no further"
    many_now = [D(30 + i, "$5 drafts") for i in range(R.TODAY_TO)]
    out = R.rank(many_now + later, {**CTX, "limit": 25})
    assert len(out) == R.TODAY_TO and all(d["at_status"] == "on_now" for d in out), "enough on now: nothing later is added"
    menu = D(50, "Luxe Value Menu items at $3 or less", start_time=None, end_time=None, scope="brand", brand_key="tb")
    assert R.is_standing(menu) and R.value_of(menu) <= R.STANDING_CAP
    assert not R.is_standing(D(51, "$3 tacos"))
    out = R.rank([menu] + many_now, CTX)
    assert menu["deal_id"] not in [d["deal_id"] for d in out], "a standing menu does not pad a full list"
    out = R.rank([menu, now[0], later[0]], CTX)
    assert [d["deal_id"] for d in out][-1] == menu["deal_id"] and out[-1]["standing"], "last, even behind 'later today'"
    assert [d["deal_id"] for d in R.rank([menu], CTX)] == [menu["deal_id"]], "unless nothing else exists"


def test_2026_12_22_when_a_deal_is_off_is_not_its_condition():
    for s in ("Mon-Fri 5-7pm; paused during special events and comedy shows.", "Not valid on Padres home game days.",
              "3-6pm (Excludes all Seahawks home games)", "Features may not be available on game days"):
        assert R.condition_of({"title": "Happy hour: $5 drafts", "summary": s}) is None, s
    for s in ("$5 drafts during Padres games", "Not on holidays. $5 drafts on game days", "$5 wings with your show ticket"):
        assert R.condition_of({"title": "$5 drafts", "summary": s}), s


def test_never_serve_sweepstakes_and_points():
    bad = ["Uncap, Scan & Win: daily instant-win game for Bonus Stars, free grande drink or bakery item",
           "Digital reload bonus: 10 Bonus Stars for $30 reload", "Enter to win free burritos for a year",
           "Double points on every order this week", "Summer sweepstakes: free pizza for a year"]
    for i, t in enumerate(bad):
        assert R.never_serve({"title": t}), t
        assert R.rank([D(i + 1, t, start_time=None, end_time=None)], CTX) == [], t
    assert R.never_serve({"title": "Free cookie", "summary": "It is a game of chance, so not a sure thing."})
    for t in ("$5 drafts", "Free chips and guac for new rewards members", "Win-win Wednesday: $3 tacos"):
        assert not R.never_serve({"title": t}), t


def test_daypart_match_and_also():
    """A daypart ask needs the deal's window to overlap that daypart's clock range (breakfast 5-11, brunch 9-15 on
    weekends, lunch 11-15, happy hour 14-19, dinner 17-22, late night 21-03) and an item class that fits."""
    day = CTX["now"].date()                                                              # a Tuesday
    M = lambda d, dp: R.daypart_match(d, [dp], day)                                      # noqa: E731
    hh = D(1, "$5 drafts", tags={"daypart": ["happy_hour"], "category": ["drinks"]})
    bk = D(2, "$3 breakfast burrito", start_time="06:00", end_time="10:00", tags={"daypart": ["breakfast"], "category": ["food"]})
    brunch = D(3, "$12 brunch plate", start_time="10:00", end_time="14:00", days=[5, 6], tags={"daypart": ["brunch"]})
    mimosas = D(9, "$15 bottomless mimosas", start_time="10:00", end_time="14:00", days=[5, 6], tags={"daypart": ["brunch"]})
    assert M(mimosas, "breakfast") is False and M(mimosas, "brunch") is True, "brunch drinks are brunch, not breakfast"
    coffee = D(4, "$2 any coffee", start_time=None, end_time=None, tags={"daypart": ["breakfast"]})
    allday = D(5, "$3 burger", start_time=None, end_time=None, tags={"category": ["food"]})
    timed = D(6, "$4 pints", start_time="11:30", end_time="14:00")                       # untagged, lunch hours
    assert M(hh, "breakfast") is False and M(bk, "breakfast") is True and M(brunch, "brunch") is True
    assert M(coffee, "breakfast") is True and M(allday, "breakfast") is False
    assert M(allday, "dinner") is True and M(timed, "dinner") is False
    assert M(timed, "lunch") is False, "lunch is something to eat: pints at lunchtime are not a lunch deal"
    assert M(D(7, "Weekday lunch: $12 bowl", start_time=None, end_time=None), "lunch") is True
    # the batteries' misses, each one a tag or a word trusted too far:
    bud = D(10, "$1 Bud Light from 2pm", start_time="14:00", end_time=None, days=[5, 6], tags={"daypart": ["brunch"]})
    assert M(bud, "brunch") is False, "2pm-close shares an hour with brunch and is beer"
    mon_hh = D(11, "$6 wells, half off apps", start_time="15:00", end_time="19:00", days=[0], tags={"daypart": ["late_night"]})
    assert M(mon_hh, "late_night") is False, "a 3-7pm happy hour is not late night, whatever its tags say"
    taco_tue = D(12, "Taco Tuesday: $3 tacos", start_time=None, end_time=None, days=[1], tags={"daypart": ["breakfast", "lunch", "dinner"]})
    assert M(taco_tue, "breakfast") is False and M(taco_tue, "dinner") is True, "tacos are not breakfast"
    early = D(13, "$10 Early Bird drink specials", start_time="17:00", end_time="18:00", tags={"daypart": ["breakfast"]})
    assert M(early, "breakfast") is False
    cocktails = D(14, "$10 cocktails all day", start_time=None, end_time=None, tags={"daypart": ["breakfast", "dinner"]})
    assert M(cocktails, "breakfast") is False, "cocktail specials are not breakfast"
    late = D(15, "$5 beers and $8 burgers", start_time="22:00", end_time="02:00")
    assert M(late, "late_night") is True and M(late, "dinner") is False
    # breakfast asked at 8am: only breakfast things in `deals`; what else is on now goes in `also`
    at8 = {"now": CTX["now"].replace(hour=8), "intent": {"dayparts": ["breakfast"], "daypart_source": "text"}}
    out, also = R.rank_split([hh, bk, brunch, coffee, allday], at8)
    assert [d["deal_id"][-1] for d in out] == ["2", "4"], [d["title"] for d in out]
    # dinner asked at 5pm: the happy hour that is on now is offered separately, never mixed in
    at5 = {**CTX, "intent": {"dayparts": ["dinner"], "daypart_source": "text"}}
    out, also = R.rank_split([hh, bk, allday], at5)
    assert [d["deal_id"][-1] for d in out] == ["5"] and [d["deal_id"][-1] for d in also] == ["1"]
    weak = D(8, "$1 off wine", tags={"daypart": ["happy_hour"]})
    assert R.rank_split([weak, allday], at5)[1] == [], "a weak deal is not worth an 'also'"
    assert len(R.rank_split([D(20 + i, "$5 drafts", tags={"daypart": ["happy_hour"]}) for i in range(6)] + [allday], at5)[1]) \
        == R.ALSO_MAX == 3


def test_daypart_ask_keeps_the_clock_and_shows_the_next_occurrences():
    """"happy hour" asked at 8:24pm: nothing is moved to 5pm. (2026-12-22) While one is on, tomorrow's are set apart
    (`other_day`), never rows of the answer; with none on that day they are the answer, with their real status."""
    ev = CTX["now"].replace(hour=20, minute=24)
    hhs = [D(i, "$5 drafts", days=[0, 1, 2, 3, 4]) for i in range(1, 12)]
    late = D(20, "$6 wells", start_time="15:00", end_time="22:00")
    r = R.rank_all(hhs + [late], {"now": ev, "intent": {"dayparts": ["happy_hour"], "daypart_source": "text"}})
    assert r["deals"][0]["deal_id"] == late["deal_id"] and r["deals"][0]["when"]["status"] == "on_now"
    assert len(r["deals"]) == 1 and len(r["other_day"]) == 11
    r = R.rank_all(hhs, {"now": ev, "intent": {"dayparts": ["happy_hour"], "daypart_source": "text"}})
    rest = r["deals"]
    assert r["other_day"] == [] and len(rest) == 11 and {d["when"]["status"] for d in rest} == {"other_day"}
    assert {d["when"]["text"] for d in rest} == {"tomorrow 4-7pm"}
    # at 9am the same ask lists today's, all of them (not five): "today 4-7pm"
    r = R.rank_all(hhs, {"now": CTX["now"].replace(hour=9), "intent": {"dayparts": ["happy_hour"], "daypart_source": "text"}})
    assert len(r["deals"]) == 11 and {d["when"]["text"] for d in r["deals"]} == {"today 4-7pm"}


def test_wording_follows_the_readers_clock():
    """An ask about Thursday 5pm made on Tuesday morning: judged at Thursday 5pm, worded for Tuesday morning."""
    tue9 = CTX["now"].replace(hour=9)
    thu5 = CTX["now"] + timedelta(days=2)
    s = R.time_status(HH, None, thu5, tue9)
    assert s["status"] == "on_now" and s["text"] == "on now until 7pm" and s["fit"] == 1.0
    assert s["shown"] == {"status": "on_then", "minutes": None, "text": "on then, Thu 4-7pm"}, s["shown"]
    assert "shown" not in R.time_status(HH, None, thu5, thu5) and "shown" not in R.time_status(HH, None, thu5)
    s = R.time_status(HH, None, CTX["now"], tue9)                    # asked at 9am about 5pm the same day
    assert s["shown"] == {"status": "on_then", "minutes": None, "text": "on then, today 4-7pm"}, s["shown"]
    far = R.time_status(HH, None, CTX["now"] + timedelta(days=9), tue9)
    assert far["shown"]["text"] == "on then, Nov 19 4-7pm", "beyond a week a weekday name is ambiguous"
    s = R.time_status(HH, None, thu5.replace(hour=14), tue9)         # asked about Thursday 2pm: it starts later that day
    assert s["status"] == "later_today" and s["shown"] == {"status": "later_today", "minutes": None, "text": "Thu 4-7pm"}
    s = R.time_status(HH, None, thu5.replace(hour=20), tue9)         # asked about Thursday 8pm: Friday's is next
    assert s["shown"]["status"] == "other_day" and s["shown"]["text"] == "Fri 4-7pm"
    assert R.schedule_text(HH) == "Mon-Fri 4-7pm" and R.schedule_text({"end_time": "19:00"}) == "daily until 7pm"
    assert R.schedule_text({"days": [3], "start_time": "18:00"}) == "Thu from 6pm"
    assert R.schedule_text({"days": [2]}) == "Wed all day" and R.schedule_text({"title": "x"}) is None
    assert R.schedule_text({"days": [0, 1, 2, 3, 6], "start_time": "22:00", "end_time": "04:00"}) == "Sun-Thu 10pm-4am"
    assert R.schedule_text({"days": [4, 5], "start_time": "20:00"}) == "Fri-Sat from 8pm"


def test_value_bundles_and_delivery():
    combo = V("Taco Tuesday: 2 tacos, side and chips for $9.99", days=[1],
              items=[{"name": "taco combo (2 tacos, big side, agua fresca, chips and salsa)", "price": 9.99}])
    plain = V("$9.99 taco", items=[{"name": "taco", "price": 9.99}])
    assert combo > 0.5 > plain, (combo, plain)
    assert R.typical_for("hot dog + bag of chips + soft drink")[1] > R.classify("hot dog")[1]
    assert R.typical_for("3 sliders")[1] == 3 * R.classify("slider")[1]
    # a list of alternatives is one item, not a bundle
    alts = "happy hour cocktail (margarita, martini or old fashioned)"
    assert R.typical_for(alts)[1] == R.classify(alts)[1]
    assert R.typical_for("bites ($9 tier: onion dip, hummus, pretzel bites)")[1] == R.classify("bites")[1]
    walk = V("Free delivery on any order", deal_type="free_item")
    assert V("Free delivery on any order", deal_type="free_item", gates=["delivery_only"]) <= 0.5 * walk + 0.01
    # the stored value is not read: a row written under older rules ranks by today's
    old = D(1, "Luxe Value Menu items at $3 or less", start_time=None, end_time=None)
    old["value"] = 0.9
    assert R.rank([old], CTX)[0]["why"]["value"] <= R.STANDING_CAP


def test_rank_shifted_ask_words_follow_the_real_clock():
    """Asking at 8am about 5pm: status and fit are judged at 5pm ("on_then"), and nothing is called "on now"."""
    out = R.rank([D(1, "$5 drafts")], {"now": CTX["now"], "ref_now": CTX["now"].replace(hour=8), "about_now": False})
    assert out[0]["why"]["time_fit"] == 1.0 and out[0]["when"]["status"] == "on_then"
    assert out[0]["when"]["text"] == "on then, today 4-7pm"


def test_brand_deals_attach_to_nearest_store_and_regions():
    venues = [{"venue_id": "n/1", "name": "Subway", "brand_key": "subway", "distance_m": 900, "addr": "1 A St, San Diego, CA 92104"},
              {"venue_id": "n/2", "name": "Subway", "brand_key": "subway", "distance_m": 200, "addr": "2 B St, San Diego, CA"},
              {"venue_id": "n/3", "name": "Dunkin'", "brand_key": "dunkin", "distance_m": 100, "addr": None},
              {"venue_id": "n/4", "name": "Local Bar", "brand_key": None, "distance_m": 50}]
    national = {"deal_id": "a" * 16, "scope": "brand", "brand_key": "subway", "regions": None, "title": "$6.99 footlong"}
    ca = {"deal_id": "b" * 16, "scope": "brand", "brand_key": "subway", "regions": '["CA","NV"]', "title": "CA special"}
    ny = {"deal_id": "c" * 16, "scope": "brand", "brand_key": "subway", "regions": ["NY"], "title": "NY special"}
    dd_ma = {"deal_id": "d" * 16, "scope": "brand", "brand_key": "dunkin", "regions": ["MA"], "title": "MA only"}
    dd_nat = {"deal_id": "e" * 16, "scope": "brand", "brand_key": "dunkin", "title": "$2 latte"}
    absent = {"deal_id": "f" * 16, "scope": "brand", "brand_key": "wendys", "title": "not here"}
    out = R.attach_brand_deals([national, ca, ny, dd_ma, dd_nat, absent], venues)
    got = {d["title"]: d["venue"]["venue_id"] for d in out}
    assert got == {"$6.99 footlong": "n/2", "CA special": "n/2", "$2 latte": "n/3"}, got
    out = R.attach_brand_deals([dd_ma], venues, default_state="MA")      # state unknown on the venue: caller's default
    assert len(out) == 1
    assert R.state_of({"addr": "1 Main St, Phoenix, AZ 85004"}) == "AZ" and R.state_of({"addr": "somewhere"}) is None


# ------------------------------------------------------------------ chains, one pipeline, paging

def CH(i, title, brand, dist=300, **kw):
    d = D(i, title, brand=brand, dist=dist, scope="brand", brand_key=brand, start_time=None, end_time=None, **kw)
    d["venue"]["opening_hours"] = "24/7"
    return d


def test_chain_offers_are_capped_and_never_above_a_local_deal_that_is_on():
    chains = [CH(100 + i, "Half off any pizza", f"chain{i}", dist=100) for i in range(6)]       # strong, and next door
    local = [D(i, "$5 drafts and $3 tacos", dist=700 + i) for i in range(1, 4)]                # decent, 9 min walk
    far = D(9, "$8 wine", dist=1500)                                                           # weak and far, but local
    r = R.rank_all(chains + local + [far], CTX)
    rows = r["deals"]
    assert [d["chain"] for d in rows] == [False, False, False, False, True, True], [d["chain"] for d in rows]
    assert [d["rank_tier"] for d in rows] == [R.TIER_NOW_NEAR] * 3 + [R.TIER_NOW] * 3, "a chain offer is never tier 1"
    assert sum(d["chain"] for d in rows[:8]) == R.CHAINS_IN_FIRST == 2
    assert r["chains"] == [], "THE chain rule (2026-11-19): two chain rows per answer while local deals answer it"
    capped = rows[4]
    assert capped["score"] <= rows[3]["score"] and capped["why"]["below"] == "local deals"
    # no local deal at all (a cold area): chains are what there is, still two in `deals` and the rest apart, one per
    # brand, CHAIN_ROWS_CEIL in all (review of #33: lifted without a ceiling, one answer showed 8 chain rows)
    r = R.rank_all(chains, CTX)
    assert len(r["deals"]) == 2 and len(r["chains"]) == 3 and r["local_any"] == 0 and r["local_known"] == 0
    assert len({d["brand_key"] for d in r["deals"] + r["chains"]}) == R.CHAIN_ROWS_CEIL == 5, "one per brand, at most 5"
    # chains decay faster with distance: the same offer 10 minutes away is a weak answer
    assert R.distance_factor(800, chain=True) < 0.1 < R.distance_factor(800)
    # a happy hour at ONE location of a chain is a venue deal, not an "everywhere" offer
    fogo = D(50, "$6 beers, $8 wine", brand="fogo", dist=300)
    assert R.rank_all([fogo], CTX)["deals"][0]["chain"] is False


def test_one_pipeline_limit_is_a_prefix_and_score_is_the_sort_key():
    import random
    rnd = random.Random(7)
    deals = []
    for i in range(1, 60):
        kind = rnd.choice(["$5 drafts", "$3 tacos", "Half off wine", "$9 burger and fries", "Happy hour", "$2 off cocktails"])
        st = rnd.choice([("16:00", "19:00"), ("20:00", "23:00"), ("11:00", "15:00"), (None, None)])
        deals.append(D(i, kind, dist=rnd.randint(50, 1500), start_time=st[0], end_time=st[1],
                       days=rnd.choice([None, [1], [2], [0, 1, 2, 3, 4]]), trust=rnd.choice(["confirmed", "reported"])))
    deals += [CH(100 + i, "$5 footlong", f"c{i}", dist=rnd.randint(50, 1500)) for i in range(8)]
    for intent in (None, {"categories": ["drinks"]}, {"dayparts": ["happy_hour"], "daypart_source": "text"}):
        full = R.rank_all(deals, {**CTX, "intent": intent})["deals"]
        for limit in (1, 2, 3, 8, 25):
            got = R.rank(deals, {**CTX, "intent": intent, "limit": limit})
            assert [d["deal_id"] for d in got] == [d["deal_id"] for d in full[:limit]], (intent, limit)
        keys = [(d["rank_tier"], -d["score"]) for d in full]
        assert keys == sorted(keys), "order = rank_tier, then score: nothing else"
        assert len({d["venue"]["venue_id"] for d in full}) == len(full), "one deal per venue"


def test_paging_means_different_places_and_ends():
    """exclude= drops the deals shown, and the other deals of those venues and brands go last (novelty x0.3 and their
    own tier), so "show me different ones" is different places; pages stay full until everything has been shown."""
    deals = []
    for v in range(1, 7):                                   # six venues, three deals each, all on now
        for k in range(3):
            deals.append(D(v * 10 + k, f"${4 + k} drafts", venue=f"node/{v}", dist=100 * v))
    deals += [CH(200 + k, f"${5 + k} combo", "mcd", dist=150) for k in range(4)]
    shown, pages, venues_by_page = [], [], []
    ex_v, ex_b = set(), set()
    for _ in range(12):
        r = R.rank_all(deals, {**CTX, "exclude": shown, "exclude_venues": ex_v, "exclude_brands": ex_b})
        page = (r["deals"])[:4]
        if not page and not r["chains"]:
            break
        pages.append(page)
        venues_by_page.append([d["venue"]["venue_id"] for d in page])
        for d in page + r["chains"]:
            shown.append(d["deal_id"])
            ex_v.add(d["venue"]["venue_id"])
            if d.get("brand_key"):
                ex_b.add(d["brand_key"])
    assert len(set(venues_by_page[0])) == 4 and not set(venues_by_page[0]) & set(venues_by_page[1][:2]), venues_by_page[:2]
    assert sorted(shown) == sorted(d["deal_id"] for d in deals), "every deal is reached, none twice"
    assert all(len(p) == 4 for p in pages[:-1]), [len(p) for p in pages]
    assert len(pages) <= 6
    repeat = [d for p in pages for d in p if d["rank_tier"] == R.TIER_REPEAT]
    assert repeat and any(d["why"]["novelty"] <= 0.3 for d in repeat)
    # a client's history decays the venue too, not just the deal
    seen = {deals[0]["deal_id"]: {"n": 1, "last_shown": CTX["now"].isoformat()}}
    r = R.rank_all(deals[:6], {**CTX, "seen": seen, "seen_places": {"node/1": 0.8}})
    assert r["deals"][0]["venue"]["venue_id"] == "node/2", "the venue shown last time gives way to another"


def test_one_bad_row_never_fails_the_request():
    good = D(1, "$5 drafts")
    bad = D(2, "$5 drafts")
    bad["venue"] = "not a venue row"
    worse = D(3, "$5 drafts", items=object(), days=object(), start_time=object())
    strict = os.environ.pop("ATLAS_RANK_STRICT", None)
    try:
        r = R.rank_all([good, bad, worse, None, 42], CTX)
    finally:
        if strict is not None:
            os.environ["ATLAS_RANK_STRICT"] = strict
    assert good["deal_id"] in [d["deal_id"] for d in r["deals"]] and bad["deal_id"] not in [d["deal_id"] for d in r["deals"]]
    assert r["skipped"] >= 3, "skipped and counted, never raised"
    # (review of PR #52) and counted by cause, so a whole class of silent drops shows in the answer's debug
    assert sum(r["skip_reasons"].values()) == r["skipped"] and all(k.startswith("rank_all: ") for k in r["skip_reasons"]), \
        r["skip_reasons"]
    os.environ["ATLAS_RANK_STRICT"] = "1"
    try:
        R.rank_all([bad], CTX)
        raise AssertionError("ATLAS_RANK_STRICT=1 raises instead of skipping")
    except AssertionError:
        raise
    except Exception:  # noqa: BLE001
        pass
    finally:
        if strict is None:
            os.environ.pop("ATLAS_RANK_STRICT", None)
        else:
            os.environ["ATLAS_RANK_STRICT"] = strict


def test_review52_a_chain_offer_with_a_days_list_is_ranked_not_skipped():
    """(review of PR #52) chain_offers.as_deal gives `days` (and may give `items`) as a list; search put it in the
    profile key `_pk`, the key was unhashable and every such row was skipped silently (1,961 skips over the 300 panel
    asks, none after the fix). Whoever builds the key, a list in it never drops the row now."""
    d = D(1, "Happy hour Mon-Fri 3-6pm: $5 drafts", days=[0, 1, 2, 3, 4], start_time="15:00", end_time="18:00",
          items=[{"name": "draft beer", "price": 5.0}])
    d["_pk"] = (d["deal_id"], None, d["title"], None, [{"name": "draft beer"}], [0, 1, 2, 3, 4])
    strict = os.environ.get("ATLAS_RANK_STRICT")
    os.environ["ATLAS_RANK_STRICT"] = "1"
    try:
        R.profile(d)
        r = R.rank_all([d], CTX)
    finally:
        if strict is None:
            os.environ.pop("ATLAS_RANK_STRICT", None)
    assert r["skipped"] == 0 and not r["skip_reasons"], r
    assert R._hashable([1, {"b": 2, "a": 1}]) == R._hashable([1, {"a": 1, "b": 2}]), "same list, same key"


def test_review52_a_gated_row_still_says_what_it_needs():
    """(review of PR #52) Chipotle's rewards-members BOGO, tagged audience "locals" by its reader, was served labelled
    "locals only" with its rewards account unsaid (needs was dropped for every gated row)."""
    d = D(1, "Buy one entree, get one free for rewards members", brand="chipotle", scope="brand", brand_key="chipotle",
          tags={"gate": ["loyalty", "locals"], "audience": ["locals"]})
    r = R.rank_all([d], {**CTX, "intent": {"items": [], "deal_types": []}})
    rows = r["deals"] + r["chains"] + r["also"]
    assert rows and rows[0].get("needs") == "a rewards account", [(x.get("needs"), x.get("note")) for x in rows]


def test_review52_close_is_not_a_clock_time():
    """(review of PR #52) Islands: "3pm - close" Monday and Thursday, "3-6:30pm" other days. The Monday row was stored
    3-6:30pm: the serve-time text completion took the other range's end. A start the words also run to close keeps no
    end; a plain "4-7pm" still completes."""
    d = {"title": "Happy hour: Sunday all day, other days 3pm to close or 3-6:30pm", "summary": "3pm to close Monday and "
         "Thursday, and 3-6:30pm Tuesday, Wednesday, Friday and Saturday", "start_time": "15:00", "end_time": None,
         "days": [0, 3]}
    assert R.with_text_schedule(d) is d
    assert R.with_text_schedule({"title": "Happy hour 4-7pm", "start_time": "16:00", "end_time": None,
                                 "days": [0]}).get("end_time") == "19:00"
    # nor the reverse: an end with a "-close" span beside it does not borrow another range's start
    e = {"title": "9pm-close and 3-6pm", "start_time": None, "end_time": "18:00", "days": [4]}
    assert R.with_text_schedule(e) is e


def test_brand_deals_stay_in_their_country():
    venues = [{"venue_id": "n/1", "brand_key": "mcdonalds", "distance_m": 200, "addr": "34 Shaftesbury Ave, London"}]
    qp = {"deal_id": "a" * 16, "scope": "brand", "brand_key": "mcdonalds", "title": "$8 Quarter Pounder meal"}
    uk = {"deal_id": "b" * 16, "scope": "brand", "brand_key": "mcdonalds", "title": "£1.99 Big Mac", "country": "GB"}
    assert [d["title"] for d in R.attach_brand_deals([qp, uk], venues, country="GB")] == ["£1.99 Big Mac"]
    assert [d["title"] for d in R.attach_brand_deals([qp, uk], venues, country="US")] == ["$8 Quarter Pounder meal"]
    assert len(R.attach_brand_deals([qp, uk], venues)) == 2, "country unknown: no check"
    tagged = {"deal_id": "c" * 16, "scope": "brand", "brand_key": "mcdonalds", "title": "£3 meal", "tags": {"country": ["gb"]}}
    assert [d["title"] for d in R.attach_brand_deals([tagged], venues, country="GB")] == ["£3 meal"], "ingest's country tag"
    assert R.attach_brand_deals([tagged], venues, country="US") == []
    assert R.attach_brand_deals([qp], venues, country="XX") == [], "'somewhere that is not the US' is enough to hold a US offer back"


def test_value_needs_evidence_of_a_discount():
    """The batteries' over-scored non-deals, by rule."""
    hh = {"deal_type": "happy_hour"}
    assert V("$5 drafts, $7 margaritas", **hh) > 0.6 > 0.4 >= V("$5 drafts, $7 margaritas"), "a time limit is the evidence"
    assert V("Chocolate mousse $9", items=[{"name": "chocolate mousse", "price": 9}]) <= 0.2, "unrecognised item, no regular price"
    assert V("Oxtails $45, short ribs $45", days=[3], items=[{"name": "oxtails", "price": 45}]) <= 0.2
    assert V("Prix fixe dinner $32", days=[1], items=[{"name": "prix fixe dinner", "price": 32}]) <= 0.4, "expensive: never high on price alone"
    assert V("$8 burger", days=[1]) >= 0.5 > V("$15 burger", days=[1])
    assert V("Burger $8 (regular $16)", items=[{"name": "burger", "price": 8, "regular_price": 16}]) >= 0.7
    assert V("3% off everything") <= 0.2 and V("5% off with cash") <= 0.2 and V("25% off everything") >= 0.35
    assert V("$1 off pints") <= 0.2 < V("$5 off pitchers")
    assert V("Free cookie with every ice cream") <= 0.25 and V("Free small fries with any purchase") <= 0.3
    assert V("Free appetizer with entree purchase") > V("Free cookie with every ice cream"), "scaled by what the add-on costs"
    assert V("Free slice, today only", valid_to="2026-11-10") >= 0.5
    assert V("Kids eat free on Sundays") <= 0.2 and V("Buy 12 bagels, get 1 free") <= 0.25
    assert V("Online orders: $5 shipping, free shipping over $50") <= R.NON_FOOD_CAP
    assert V("Free corkage on Mondays") <= R.NON_FOOD_CAP and V("20% off parking with dinner") <= R.NON_FOOD_CAP
    chain = {"scope": "brand", "items": [{"name": "Quarter Pounder with Cheese meal with medium fries and a drink", "price": 8}]}
    assert V("$8 Quarter Pounder with Cheese meal", **chain) <= 0.3, "a national everyday price is not a bar deal"
    # ingest's basis tags, when present, decide: no discount basis and nothing computable -> low
    priced = {"items": [{"name": "draft beer", "price": 5}], "deal_type": "happy_hour"}
    assert V("$5 drafts", **priced, tags={"basis": ["time_limited"]}) > 0.5
    assert V("$5 drafts", **priced, tags={"basis": ["special_price"]}) > 0.5, "the venue's own claim of a special price"
    assert V("$5 drafts", **priced, tags={"basis": ["days_unstated"]}) <= 0.2
    assert V("$5 drafts", **priced, tags={"basis": ["hours_unstated", "days_unstated"]}) <= 0.2
    assert V("Value menu", tags={"basis": ["standing_value_menu"]}, items=[{"name": "taco", "price": 1}]) <= R.STANDING_CAP
    assert V("Free taco", tags={"basis": ["signup_reward"]}) <= 0.5 * V("Free taco") + 0.01
    assert V("Happy hour") <= 0.15, "no prices: stays low until ingest fills them in"


# ------------------------------------------------------------------ labelled ordering: real deals from the graph
# 42 deals copied from data/atlas.db on 2026-11-09 (title, type, schedule, items, gates: exactly as stored), each
# labelled by hand: "strong" = an obvious real discount a person would walk to; "weak" = a menu price, a trivial or
# conditional saving, an expensive set menu, or not a food deal at all. The battery reports found weak ones ranked
# above strong ones ("Free cookie with every ice cream" #1 above $0.99 wings; "Online orders: $5 shipping" #6).
LABELLED = json.loads(r"""[
    ["strong", {"scope": "venue", "title": "Weekday happy hour 5-7 PM: $5 wells and drafts, $5 hot dog combo, $7 classic cocktails", "deal_type": "happy_hour", "days": [0, 1, 2, 3, 4], "start_time": "17:00", "end_time": "19:00", "price": 5.0, "items": [{"name": "well drinks", "price": 5.0}, {"name": "select draft beer", "price": 5.0}, {"name": "hot dog + bag of chips + soft drink", "price": 5.0}, {"name": "select draft + hot dog", "price": 6.0}, {"name": "select shooters", "price": 6.0}, {"name": "classic cocktail (margarita, old fashioned or mule)", "price": 7.0}]}],
    ["strong", {"scope": "venue", "title": "$1 oysters each all day Tuesday at participating locations", "deal_type": "price_point", "days": [1], "price": 1.0, "items": [{"name": "fresh oysters (each)", "price": 1.0}]}],
    ["strong", {"scope": "venue", "title": "Thursday 9pm-close: $1 mini cherry bombs, $1 well mixers, $2 domestic drafts", "deal_type": "price_point", "days": [3], "start_time": "21:00", "price": 1.0, "items": [{"name": "mini cherry bomb", "price": 1.0}, {"name": "well mixer", "price": 1.0}, {"name": "domestic draft", "price": 2.0}, {"name": "quad well mixer", "price": 4.0}, {"name": "well mixers", "price": 1.0}, {"name": "quad well mixers", "price": 4.0}]}],
    ["strong", {"scope": "venue", "title": "40-cent wings Wednesdays from 9pm until gone, dine-in only", "deal_type": "price_point", "days": [2], "start_time": "21:00", "price": 0.4, "items": [{"name": "wings", "price": 0.4}], "tags": {"gate": ["dine_in"]}}],
    ["strong", {"scope": "venue", "title": "Half-off tacos Tuesdays 4-7pm", "deal_type": "happy_hour", "days": [1], "start_time": "16:00", "end_time": "19:00", "savings_pct": 0.5, "items": [{"name": "tacos"}]}],
    ["strong", {"scope": "venue", "title": "2-for-1 classic cocktails, every day 6pm-7pm", "deal_type": "happy_hour", "start_time": "18:00", "end_time": "19:00", "savings_pct": 0.5, "items": [{"name": "classic cocktail (2-for-1)"}]}],
    ["strong", {"scope": "venue", "title": "Happy hour 4–7pm: half off all taps", "deal_type": "happy_hour", "start_time": "16:00", "end_time": "19:00", "savings_pct": 0.5, "items": [{"name": "all taps"}]}],
    ["strong", {"scope": "venue", "title": "Monday wing night: half-price wings and tenders, 4–11pm", "deal_type": "percent_off", "days": [0], "start_time": "16:00", "end_time": "23:00", "savings_pct": 0.5, "items": [{"name": "wings or tenders"}, {"name": "wings and tenders"}]}],
    ["strong", {"scope": "venue", "title": "Daily 3–6 PM happy hour: $3.75 well cocktails, house wines, select beers; $0.99 wings, $1.99 tacos", "deal_type": "happy_hour", "start_time": "15:00", "end_time": "18:00", "price": 3.75, "items": [{"name": "well cocktails", "price": 3.75}, {"name": "house wines", "price": 3.75}, {"name": "select beers", "price": 3.75}, {"name": "buffalo wings", "price": 0.99}, {"name": "fish or turkey tacos", "price": 1.99}]}],
    ["strong", {"scope": "venue", "title": "$3 tacos and $3 Tecates on Tuesdays", "deal_type": "price_point", "days": [1], "price": 3.0, "items": [{"name": "taco", "price": 3.0}, {"name": "tecate", "price": 3.0}]}],
    ["strong", {"scope": "venue", "title": "$4 Bud/Bud Light, $5 wells, $6 wine daily 3–7pm", "deal_type": "happy_hour", "start_time": "15:00", "end_time": "19:00", "price": 4.0, "items": [{"name": "bud / bud light", "price": 4.0}, {"name": "well drinks", "price": 5.0}, {"name": "red or white wine by the glass", "price": 6.0}]}],
    ["strong", {"scope": "venue", "title": "Happy hour Sun-Fri 5-7pm: $1.50 oysters, $7 drafts, $8 wine, $9 cocktails, snacks $9-13", "deal_type": "happy_hour", "days": [0, 1, 2, 3, 4, 6], "start_time": "17:00", "end_time": "19:00", "price": 1.5, "items": [{"name": "fresh east coast oysters", "price": 1.5}, {"name": "signature cocktails", "price": 9.0}, {"name": "wine by the glass", "price": 8.0}, {"name": "draft beer and sangria", "price": 7.0}, {"name": "happy hour snacks (fried calamari, mac & cheese, fries", "price": 9.0}]}],
    ["strong", {"scope": "venue", "title": "Thursday $2 draft night from 7pm (Bud Light, Michelob Ultra, Coors Light)", "deal_type": "price_point", "days": [3], "start_time": "19:00", "price": 2.0, "items": [{"name": "bud light, michelob ultra, coors light draft", "price": 2.0}, {"name": "truly wild berry spiked seltzer", "price": 2.0}]}],
    ["strong", {"scope": "venue", "title": "Happy hour 4-7pm: $7 draft pints, $8 wells and margaritas, $9 cosmos and house wine, $2 oysters and clams", "deal_type": "happy_hour", "start_time": "16:00", "end_time": "19:00", "price": 7.0, "items": [{"name": "select draft pints", "price": 7.0}, {"name": "well drinks", "price": 8.0}, {"name": "margaritas and daiquiris", "price": 8.0}, {"name": "cosmopolitans", "price": 9.0}, {"name": "champagne cocktails", "price": 9.0}, {"name": "house wine", "price": 9.0}, {"name": "blue point oysters on the half shell (each)", "price": 2.0}, {"name": "little neck clams on the half shell (each)", "price": 2.0}]}],
    ["strong", {"scope": "venue", "title": "Wine Wednesday: half off bottles of wine, all day Wednesday", "deal_type": "percent_off", "days": [2], "savings_pct": 0.5, "items": [{"name": "bottle of wine"}]}],
    ["strong", {"scope": "venue", "title": "Half-off drinks and $3 sliders, Mon–Fri noon–7pm", "deal_type": "special", "days": [0, 1, 2, 3, 4], "start_time": "12:00", "end_time": "19:00", "price": 3.0, "savings_pct": 0.5, "items": [{"name": "all drinks"}, {"name": "slider", "price": 3.0}]}],
    ["strong", {"scope": "venue", "title": "$1 oysters, $6 draft beers, $9 wine at happy hour, Thu–Fri 1–7pm", "deal_type": "happy_hour", "days": [3, 4], "start_time": "13:00", "end_time": "19:00", "price": 1.0, "items": [{"name": "$1 oysters", "price": 1.0}, {"name": "draft beers", "price": 6.0}, {"name": "wine", "price": 9.0}]}],
    ["strong", {"scope": "venue", "title": "$2 oysters, $4 shrimp cocktail, $12 cocktails at happy hour, daily 3–5pm", "deal_type": "happy_hour", "start_time": "15:00", "end_time": "17:00", "price": 2.0, "items": [{"name": "east coast oysters", "price": 2.0}, {"name": "shrimp cocktail", "price": 4.0}, {"name": "cocktails", "price": 12.0}]}],
    ["strong", {"scope": "venue", "title": "Taco Tuesday: $3 tacos, $4 Corona or Tecate, $8 margaritas", "deal_type": "price_point", "days": [1], "price": 3.0, "items": [{"name": "tacos", "price": 3.0}, {"name": "corona or tecate", "price": 4.0}, {"name": "margaritas", "price": 8.0}]}],
    ["weak", {"scope": "venue", "title": "Free cookie with every ice cream", "deal_type": "free_item", "price": 0.0, "items": [{"name": "free cookie with ice cream", "price": 0.0}]}],
    ["weak", {"scope": "venue", "title": "Online orders: $5 shipping under $50, free shipping over $50", "deal_type": "special", "price": 5.0, "items": [{"name": "shipping on orders under $50", "price": 5.0}, {"name": "shipping on orders over $50", "price": 0.0}], "tags": {"gate": ["min_spend"]}}],
    ["weak", {"scope": "venue", "title": "Chocolate mousse $9 on Mondays", "deal_type": "price_point", "days": [0], "price": 9.0, "items": [{"name": "chocolate mousse", "price": 9.0}]}],
    ["weak", {"scope": "venue", "title": "Kids eat free Sunday–Thursday with every adult main", "deal_type": "free_item", "days": [0, 1, 2, 3, 6], "price": 0.0, "items": [{"name": "kids meal free with every adult main", "price": 0.0}], "tags": {"gate": ["kids"]}}],
    ["weak", {"scope": "brand", "title": "$5 off Thanksgiving Turkey Cake pre-order (Early Bird Special)", "deal_type": "amount_off", "valid_to": "2026-11-15", "savings_abs": 5.0, "items": [{"name": "turkey cake pre-order"}]}],
    ["weak", {"scope": "brand", "title": "$8 Quarter Pounder with Cheese meal with medium fries and a drink", "deal_type": "bundle", "price": 8.0, "items": [{"name": "quarter pounder with cheese meal", "price": 8.0}]}],
    ["weak", {"scope": "venue", "title": "Weekly dinner specials: oxtails $45, turkey wings $27, short ribs $45, lamb chops $30", "deal_type": "special", "start_time": "11:00", "end_time": "22:00", "price": 45.0, "items": [{"name": "wed oxtails with salad and a side", "price": 45.0}, {"name": "thu stewed turkey wings with cornbread dressing", "price": 27.0}, {"name": "fri/sat grilled bbq short ribs of beef", "price": 45.0}, {"name": "fri/sat/sun petite marinated grilled lamb chops", "price": 30.0}, {"name": "fri/sat/sun southern-style chitterlings", "price": 30.0}]}],
    ["weak", {"scope": "venue", "title": "Thanksgiving specials: half duck $56, kung pao sweet potatoes $14, egg fried rice $18", "deal_type": "special", "valid_to": "2026-11-26", "price": 56.0, "items": [{"name": "crispy sichuan roast half duck with 5-spice cranberries", "price": 56.0}, {"name": "kung pao sweet potatoes", "price": 14.0}, {"name": "happy family egg fried rice", "price": 18.0}]}],
    ["weak", {"scope": "venue", "title": "Regular coffee $3, $4.50 or $6 until 12 PM", "deal_type": "price_point", "end_time": "12:00", "price": 3.0, "items": [{"name": "regular coffee", "price": 3.0}]}],
    ["weak", {"scope": "venue", "title": "3% off seasonal coffee and pastry favorites", "deal_type": "percent_off", "start_time": "07:00", "end_time": "14:00", "savings_pct": 0.03, "items": [{"name": "seasonal favorites (coffee and pastry)"}]}],
    ["weak", {"scope": "venue", "title": "Daily fish or scallop special for $23", "deal_type": "price_point", "price": 23.0, "items": [{"name": "fish special", "price": 23.0}, {"name": "scallop special", "price": 23.0}]}],
    ["weak", {"scope": "venue", "title": "Prix fixe multi-course menus at $35 (lunch only), $40, $45 and $55", "deal_type": "price_point", "price": 35.0, "items": [{"name": "$35 menu (lunch only): house salad, chicken parmigiano with", "price": 35.0}, {"name": "$40 menu: caesar salad, choice of spaghetti bolognese /", "price": 40.0}, {"name": "$45 menu: fried calamari, spinach salad, choice of", "price": 45.0}, {"name": "$55 menu: bruschetta or antipasto, arugula salad, choice of", "price": 55.0}], "tags": {"gate": ["dine_in"]}}],
    ["weak", {"scope": "venue", "title": "Wednesdays: half dozen wings for $12", "deal_type": "price_point", "days": [2], "price": 12.0, "items": [{"name": "half dozen housemade wings", "price": 12.0}]}],
    ["weak", {"scope": "brand", "title": "$0 delivery fee on Smoked Brisket orders ($10 min) via app or Chipotle.com, Nov 5–18", "deal_type": "special", "valid_to": "2026-11-18", "price": 0.0, "items": [{"name": "delivery fee on smoked brisket order", "price": 0.0}], "tags": {"gate": ["delivery_only", "min_spend"]}}],
    ["weak", {"scope": "brand", "title": "Doctor Doom 25-count Munchkins tin for $14.99 (Avengers: Doomsday collab)", "deal_type": "price_point", "price": 14.99, "items": [{"name": "doctor doom 25-count munchkins tin", "price": 14.99}]}],
    ["weak", {"scope": "venue", "title": "20% off Dock Parking Garage (888 7th Ave) with restaurant voucher stamp", "deal_type": "percent_off", "savings_pct": 0.2, "items": [{"name": "parking at dock parking garage"}], "tags": {"gate": ["dine_in"]}}],
    ["weak", {"scope": "venue", "title": "Free corkage: one 750mL bottle per table, $50 for each additional bottle", "deal_type": "free_item", "price": 0.0, "items": [{"name": "corkage, first 750ml bottle per table", "price": 0.0}, {"name": "corkage, each additional 750ml bottle", "price": 50.0}], "tags": {"gate": ["dine_in"]}}],
    ["weak", {"scope": "venue", "title": "10% off your first meal, Monday to Friday, for first-time diners", "deal_type": "percent_off", "days": [0, 1, 2, 3, 4], "savings_pct": 0.1, "items": [{"name": "first meal (10% off)"}], "tags": {"gate": ["new_customer"]}}],
    ["weak", {"scope": "venue", "title": "Sunday brunch 9am–2pm: adults $35, kids 2–10 $15", "deal_type": "price_point", "days": [6], "start_time": "09:00", "end_time": "14:00", "price": 35.0, "items": [{"name": "brunch, adult", "price": 35.0}, {"name": "brunch, kids ages 2–10", "price": 15.0}]}],
    ["weak", {"scope": "venue", "title": "Lunch omakase sets $32, $38 or $58, daily 12:30–2:30pm", "deal_type": "bundle", "start_time": "12:30", "end_time": "14:30", "price": 32.0, "items": [{"name": "namba lunch omakase (10 courses)", "price": 32.0}, {"name": "izu lunch omakase (11 courses)", "price": 38.0}, {"name": "chiba lunch omakase (16 courses)", "price": 58.0}], "tags": {"gate": ["dine_in"]}}],
    ["weak", {"scope": "venue", "title": "Afternoon tea with bottomless crémant for £62 per person, served daily", "deal_type": "bundle", "price": 62.0, "items": [{"name": "afternoon tea with bottomless crémant", "price": 62.0}]}],
    ["weak", {"scope": "venue", "title": "Thursday: bottomless margaritas plus an entree for $48, 65-minute limit", "deal_type": "bundle", "days": [3], "price": 48.0, "items": [{"name": "bottomless margaritas + entree", "price": 48.0}], "tags": {"gate": ["dine_in"]}}],
    ["weak", {"scope": "venue", "title": "Buy 12 bagels, get 1 free (dozen $26.99)", "deal_type": "free_item", "price": 26.99, "items": [{"name": "dozen bagels", "price": 26.99}]}]
]""")


def test_labelled_real_deals_strong_above_weak():
    strong = [(R.value_of({**r, "gates": (r.get("tags") or {}).get("gate")}), r["title"]) for label, r in LABELLED if label == "strong"]
    weak = [(R.value_of({**r, "gates": (r.get("tags") or {}).get("gate")}), r["title"]) for label, r in LABELLED if label == "weak"]
    assert len(strong) >= 18 and len(weak) >= 22
    assert min(strong)[0] >= 0.6, min(strong)
    assert max(weak)[0] <= 0.4, max(weak)
    # and the order by value puts every strong one above every weak one
    scored = sorted(((R.value_of({**r, "gates": (r.get("tags") or {}).get("gate")}), label) for label, r in LABELLED), reverse=True)
    labels = [label for _, label in scored]
    assert "weak" not in labels[:labels.index("weak")] and "strong" not in labels[labels.index("weak"):], labels


# ------------------------------------------------------------------ round 4: "on" while the venue is shut

def test_a_deal_is_on_only_inside_its_window_and_the_venues_opening_hours():
    """Round 4 (all three testers' top finding): deals were "on" at venues that were shut. On = deal window ∩ opening
    hours: closed days, split hours, a late opening and an early close all count."""
    hh = {"title": "$5 drafts", "start_time": "15:00", "end_time": "19:00", "days": [0, 1, 2, 3, 4]}
    late_open = {"opening_hours": "Mo-Su 17:00-23:00"}                        # U31: opens at 5pm
    s = R.time_status(hh, late_open, at(16, 30))
    assert s["status"] == "starts_soon" and s["text"] == "starts at 5pm, until 7pm", s
    s = R.time_status(hh, late_open, at(17, 30))
    assert s["status"] == "on_now" and s["text"] == "on now until 7pm" and s["certainty"] == "stated", s
    split = {"opening_hours": "Mo-Su 11:30-14:30,17:00-22:00"}                # Sushi Deli: closed 2:30-5
    assert R.time_status(hh, split, at(16, 30))["status"] == "starts_soon"
    assert R.time_status(hh, split, at(17, 5))["status"] == "on_now"
    closed_tue = {"opening_hours": "Mo,We-Su 11:00-21:00; Tu off"}            # Harbor Fish: closed Tuesdays
    s = R.time_status(hh, closed_tue, at(17))
    assert s["status"] == "other_day" and s["text"] == "tomorrow 3-7pm", s
    weekday = {"title": "Weekday special: fish & chips $16.99 (regular $19.49)", "days": [0, 1, 2, 3, 4]}
    assert R.time_status(weekday, closed_tue, at(13))["status"] == "other_day"
    # (Thursday: the Wednesday after TUE is Veterans Day, when a weekday deal is hedged as a holiday)
    assert R.time_status(weekday, closed_tue, at(13) + timedelta(days=2))["status"] == "on_now"
    # a 10pm-2am special at a place that closes at midnight on a Monday ends at midnight (Domino's "ends in 37 min")
    late = {"title": "$5 pints", "start_time": "22:00", "end_time": "02:00"}
    midnight = {"opening_hours": "Su-Th 11:00-24:00; Fr,Sa 11:00-26:00"}
    assert R.time_status(late, midnight, at(23, 30))["text"] == "ends in 30 min"
    assert R.time_status(late, midnight, at(1, 20))["status"] != "on_now", "Tue 01:20: closed at midnight on Monday"
    sat = TUE + timedelta(days=5)                                             # Sunday 01:20: Saturday's night runs to 2am
    assert R.time_status(late, midnight, at(1, 20, day=sat))["status"] == "on_now"
    # "from 10pm" with no end: never past the close, and nothing once the venue is shut
    open_end = {"title": "Late happy hour", "start_time": "22:00"}
    assert R.time_status(open_end, midnight, at(1, 20))["status"] != "on_now"
    assert R.time_status(open_end, midnight, at(23))["text"] == "started at 10pm, end not listed"
    # two rules for one day that do not overlap are two services (lunch and dinner), not a replacement; overlapping
    # rules follow the OSM rule (the later one wins); "A || B" is open in either
    assert R.opening_spans("Mo-Su 12:00-16:00; Mo-Th,Su 17:00-22:00; Fr,Sa 17:00-22:30", 1) == [(720, 960), (1020, 1320)]
    assert R.opening_spans("Mo-Su 10:00-22:00; Su 12:00-18:00", 6) == [(720, 1080)]
    assert R.opening_spans("Mo-Su 11:00-22:00; Tu off", 1) == []
    assert R.open_spans({"opening_hours": 'Mo-Fr 11:00-16:00 "cafe"||Mo-Th 17:00-24:00 "bar"'}, TUE.date())[0] == [(660, 960), (1020, 1440)]
    assert R.time_status(hh, {"opening_hours": "closed"}, at(17)) is None, "a venue mapped as closed serves nothing"
    # is_open: the helper the measurement uses
    assert R.is_open(midnight, at(1, 20).replace(tzinfo=None)) is False and R.is_open(midnight, at(23).replace(tzinfo=None)) is True
    assert R.is_open({}, at(12).replace(tzinfo=None)) is None and R.is_open(split, at(15).replace(tzinfo=None)) is False


def test_all_day_and_hourless_deals_follow_the_venue_and_the_menu_not_the_calendar():
    """ "Today all day" at 8am: Fogo de Chão (opens 11:30), Hennessey's (a $7 burger at a bar open from 7am), a
    McDonald's Quarter Pounder meal. An all-day deal on lunch-or-later items does not start in the morning; one
    named for a day ends with that day."""
    steak = {"opening_hours": "Mo-Th 11:30-22:00; Fr,Sa 11:30-22:30; Su 11:30-21:00"}
    wine = {"title": "Half-price bottles of wine, Mon-Thu all day", "days": [0, 1, 2, 3]}
    s = R.time_status(wine, steak, at(8))
    assert s["status"] == "later_today" and s["text"] == "today from 11:30am (when it opens)", s
    assert R.time_status(wine, steak, at(12))["text"] == "on now until 10pm"
    assert R.time_status(wine, steak, at(22, 30))["status"] == "other_day"
    bar = {"opening_hours": "Mo-Su 07:00-02:00"}                              # open at 7am, but a burger is not breakfast
    burger = {"title": "$7 smash burger every Tuesday (regularly $18)", "days": [1]}
    s = R.time_status(burger, bar, at(8))
    assert s["status"] == "later_today" and "11am" in s["text"], s
    bloody = {"title": "$7.50 bloody mary until noon", "end_time": "12:00"}   # an explicit morning drink is fine
    assert R.time_status(bloody, bar, at(8))["status"] == "on_now"
    qp = {"scope": "brand", "title": "$8 Quarter Pounder with Cheese meal with medium fries and a drink"}
    mcd = {"opening_hours": "24/7", "brand_key": "mcdonalds", "amenity": "fast_food"}
    assert R.time_status(qp, mcd, at(8))["status"] == "later_today", "a chain lunch item is not on at 8am"
    assert R.time_status(qp, mcd, at(10, 45))["status"] == "on_now" and R.time_status(qp, mcd, at(2))["status"] == "on_now"
    mcmuffin = {"scope": "brand", "title": "$4 breakfast meal: Sausage McMuffin, hash browns, small coffee", "end_time": "10:30"}
    assert R.time_status(mcmuffin, mcd, at(8))["status"] == "on_now"
    closed = {"opening_hours": "Mo-Su 10:00-24:00", "brand_key": "dominos"}   # a chain offer at a store that is shut
    pizza = {"scope": "brand", "title": "$7.99 carryout large 1-topping pizza"}
    assert R.time_status(pizza, closed, at(1, 20))["status"] != "on_now"
    # "Mon all day" asked at Tue 00:24 / 01:24 (Urban Rio, Arch City Tavern: the venue's hours run past midnight)
    mon = TUE - timedelta(days=1)
    tavern = {"opening_hours": "Mo,We-Fr 15:00-02:30; Sa-Su 11:00-02:30"}
    burger_mon = {"title": "Mon all day: $10 burger (Burger Monday)", "days": [0]}
    assert R.time_status(burger_mon, tavern, at(23, day=mon))["status"] == "on_now"
    s = R.time_status(burger_mon, tavern, at(1, 24))
    assert s["status"] == "other_day" and s["text"] == "Mon from 3pm (when it opens)", s
    # an hour-less brunch deal is over by mid-afternoon (brunch drinks led Saturday 23:30)
    sat = TUE + timedelta(days=4)
    mimosa = {"title": "$20 bottomless mimosas, Sat & Sun", "days": [5, 6]}
    assert R.time_status(mimosa, bar, at(12, day=sat))["status"] == "on_now"
    assert R.time_status(mimosa, bar, at(23, 30, day=sat))["status"] != "on_now"


def test_unknown_opening_hours_are_a_conservative_prior_and_never_asserted():
    """40% of deal venues have no opening hours on the map. Then nothing all-day, hour-less or open-ended is
    asserted: a prior by venue type decides whether it may be "likely on", worded "opening hours not listed"."""
    assert R.venue_kind({"amenity": "bar"}) == "bar" and R.venue_kind({"name": "Novak's Tavern & Patio"}) == "bar"
    assert R.venue_kind({"amenity": "restaurant", "cuisine": "steak_house"}) == "restaurant"
    assert R.venue_kind({"amenity": "cafe"}) == "cafe" and R.venue_kind({"name": "Broad Nosh Bagels"}) == "cafe"
    assert R.venue_kind({"brand_key": "mcdonalds"}) == "fast_food" and R.venue_kind({}) == "restaurant"
    bar, taqueria = {"amenity": "bar", "name": "U31"}, {"amenity": "restaurant", "cuisine": "mexican", "name": "La Doña"}
    allday = {"title": "$4 wells and $5 drafts, Sunday-Thursday all day (happy hour)", "days": [0, 1, 2, 3, 6], "deal_type": "happy_hour"}
    for h, m in ((8, 0), (12, 15), (16, 30)):                                  # U31 opens at 5pm
        s = R.time_status(allday, bar, at(h, m))
        assert s["status"] == "later_today" and s["text"] == "today all day", (h, s)
    s = R.time_status(allday, bar, at(18))
    assert s["status"] == "on_now" and s["certainty"] == "likely" and s["fit"] < 1.0, s
    assert s["text"] == "Sun-Thu, all day", s
    assert R.time_status(allday, bar, at(0, 24))["status"] != "on_now", "after midnight on a weeknight: not even a bar"
    taco = {"title": "Taco Tuesday, all day Tuesdays", "days": [1]}
    assert R.time_status(taco, taqueria, at(8))["status"] == "later_today"
    assert R.time_status(taco, taqueria, at(13))["text"] == "Tue, all day"
    assert R.time_status(taco, taqueria, at(22, 30))["status"] != "on_now", "a kitchen with unknown hours is not assumed open at 10:30pm"
    sake = {"title": "50% off all sake"}                                       # BBF at Tue 01:20
    assert R.time_status(sake, {"amenity": "restaurant", "cuisine": "japanese"}, at(1, 20))["status"] != "on_now"
    # only an end is stated ("until 6pm"): the start is a guess, so it is never "starts at" and is hedged while on
    until = {"title": "$1 off all beers at weekday happy hour until 6pm", "end_time": "18:00", "days": [0, 1, 2, 3, 4],
             "tags": {"daypart": ["happy_hour"]}}
    s = R.time_status(until, {"amenity": "pub"}, at(12))
    assert s["status"] == "later_today" and s["text"] == "today until 6pm" and s["minutes"] is None, s   # Starr Hill: no "starts soon"
    s = R.time_status(until, {"amenity": "pub"}, at(17))
    assert s["text"] == "until 6pm, start not listed" and s["certainty"] == "likely", s
    # a deal that states BOTH its hours is trusted at a venue with no hours listed
    s = R.time_status({"title": "$5 drafts", "start_time": "16:00", "end_time": "19:00"}, bar, at(17))
    assert s["status"] == "on_now" and s["certainty"] == "stated" and s["text"] == "on now until 7pm", s
    # a coffee deal at a cafe is on in the morning; hour-less deals at a cafe are not "likely on" at 10:30pm (Soup Peddler)
    smoothie = {"title": "$1 off a different smoothie or juice every day", "tags": {"basis": ["amount_off", "hours_unstated"], "daypart": ["dinner", "late_night"]}}
    cafe = {"amenity": "cafe", "name": "Soup Peddler"}
    assert R.time_status(smoothie, cafe, at(9))["text"] == "every day, hours not listed"
    assert R.time_status(smoothie, cafe, at(22, 30))["status"] != "on_now"
    # in a ranking: likely rows are hedged and never tier 1
    row = R.rank([D(1, allday["title"], dist=100, start_time=None, end_time=None, days=[0, 1, 2, 3, 6], deal_type="happy_hour",
                    venue_extra={"amenity": "bar"})], {"now": at(18)})[0]
    assert row["rank_tier"] == R.TIER_NOW and row["when"]["hedged"] is True, row["when"]


def test_map_hours_that_cannot_be_right_are_not_believed():
    """Fogo de Chão NYC is mapped "Mo-Th 23:30-22:30" (a typo for 11:30): its Mon-Thu all-day deal was served "on
    then, Fri all day" at Friday 19:30. And stored hours that leave a deal no time at all are a conflict, not a "never"."""
    fogo = {"opening_hours": "Mo-Th 23:30-22:30, Fr 11:30-23:00, Sa 11:30-23:00, Su 11:30-22:00", "amenity": "restaurant"}
    wine = {"title": "Half-price bottles of wine, Mon-Thu all day", "days": [0, 1, 2, 3]}
    fri = TUE + timedelta(days=3)
    s = R.time_status(wine, fogo, at(19, 30, day=fri), at(9))
    assert s["status"] == "other_day" and s["shown"]["text"].startswith("Mon all day"), s
    assert R.open_spans(fogo, TUE.date()) == (None, None) and R.open_spans(fogo, fri.date())[0] == [(690, 1380)]
    s = R.time_status(wine, fogo, at(13))                                      # Tuesday: hours unknown, so hedged
    assert s["status"] == "on_now" and s["certainty"] == "likely" and s["text"] == "Mon-Thu, all day", s
    # Bodega 88: mapped 10:00-22:00, its own site says "late night 10pm-1am". One of them is wrong: hedged
    b88 = {"opening_hours": "Mo-Su 10:00-22:00"}
    late = {"title": "Late night 10pm-1am: second drink half price", "start_time": "22:00", "end_time": "01:00"}
    assert R.hours_conflict(late, b88) and not R.hours_conflict({"start_time": "20:00", "end_time": "00:00"}, b88)
    s = R.time_status(late, b88, at(23))
    assert s["status"] == "on_now" and s["certainty"] == "likely" and s["text"] == "10pm-1am; the listed opening hours differ", s
    # a Tuesday deal at a venue mapped as closed on Tuesdays: same
    tue = {"title": "Tuesday: $5 tacos and pacificos", "days": [1]}
    assert R.hours_conflict(tue, {"opening_hours": "We-Su 11:00-22:00"})
    assert R.time_status(tue, {"opening_hours": "We-Su 11:00-22:00"}, at(13))["certainty"] == "likely"


def test_a_window_that_started_the_evening_before_keeps_that_evenings_name():
    """Friday-night deals asked about at Saturday 00:30 read "Sat from 8pm" / "Sat 10pm-1am" (Gin Mill, Bodega 88)."""
    gin = {"opening_hours": "Th-Sa 11:30-04:00; Mo-We,Su 11:30-02:00"}
    fri_night = {"title": "$10 shot & beer", "days": [4], "start_time": "20:00"}
    sat0030 = at(0, 30, day=TUE + timedelta(days=4))
    s = R.time_status(fri_night, gin, sat0030, at(9))
    assert s["status"] == "on_now" and s["shown"] == {"status": "on_then", "minutes": None, "text": "Fri from 8pm, end not listed"}, s
    stated = {"title": "$5 wells", "days": [4], "start_time": "22:00", "end_time": "01:00"}
    assert R.time_status(stated, gin, sat0030, at(9))["shown"]["text"] == "on then, Fri 10pm-1am"
    # an hour-less Friday special is not carried into Saturday morning (Keg & Lantern)
    fish = {"title": "Friday: fish'n'chips & draft for $25", "days": [4], "tags": {"basis": ["bundle_price", "hours_unstated", "time_limited"],
                                                                                 "daypart": ["dinner", "late_night", "lunch"]}}
    assert R.time_status(fish, {"opening_hours": "Mo-Th 11:00-02:00; Fr-Sa 11:00-04:00"}, sat0030)["status"] != "on_now"


# ------------------------------------------------------------------ round 4: what fits the hour, what is a deal at all

def test_breakfast_time_shows_only_what_fits_a_morning_and_does_not_pad():
    """Round 4: 0 of 8 NYC points had a usable breakfast #1 (wine, oysters, negroni pasta, burgers, sign-ups)."""
    morning = {"now": at(8), "intent": {"dayparts": ["breakfast"], "daypart_source": "clock"}}
    cafe = {"amenity": "cafe"}
    coffee = D(1, "$2 any coffee before 10am", dist=600, start_time="07:00", end_time="10:00", venue_extra=cafe)
    wine = D(2, "$5 wine, daily 8am-10pm", dist=50, start_time="08:00", end_time="22:00")        # on, but not a morning deal
    lunch = D(3, "$12 lunch special", dist=60, start_time="11:00", end_time="15:00")
    oysters = D(4, "$1 oysters all day Tuesday", dist=70, start_time=None, end_time=None, days=[1])
    bloody = D(5, "$7 bloody mary until noon", dist=700, start_time="07:00", end_time="12:00")
    for d in (coffee, bloody):
        assert R.morning_ok(d, d["venue"]), d["title"]
    for d in (wine, lunch, oysters, D(6, "Negroni and pasta $20"), D(7, "$8 burger and fries")):
        assert not R.morning_ok(d, d["venue"]), d["title"]
    assert R.morning_ok(D(8, "20% off your order", venue_extra=cafe), cafe) and not R.morning_ok(D(9, "$5 drafts", venue_extra=cafe), cafe)
    out = R.rank([coffee, wine, lunch, oysters, bloody], {**morning, "limit": 25})
    assert sorted(d["deal_id"] for d in out) == sorted([coffee["deal_id"], bloody["deal_id"]]), [(d["title"], d["rank_tier"]) for d in out]
    # nothing that fits a morning: at most three later rows, each plainly later (never "on now")
    out = R.rank([wine, lunch, oysters], {**morning, "limit": 25})
    assert len(out) <= 3 and all(d["rank_tier"] >= R.TIER_LATER for d in out), [(d["title"], d["rank_tier"]) for d in out]
    assert next(d for d in out if d["deal_id"] == wine["deal_id"])["when"]["off_hour"] == "not a morning deal"
    # asked in words: the same test, whatever hours the deal keeps
    day = at(8).date()
    assert R.daypart_match(coffee, ["breakfast"], day) and R.daypart_match(bloody, ["breakfast"], day)
    assert not R.daypart_match(wine, ["breakfast"], day) and not R.daypart_match(oysters, ["breakfast"], day)
    # late at night a brunch deal that is nominally "on" gives way
    late = {"now": at(23, 30, day=TUE + timedelta(days=4)), "intent": {"dayparts": ["late_night"], "daypart_source": "clock"}}
    brunchy = D(10, "Brunch special: $25 bottomless mimosas", dist=50, start_time="10:00", end_time="23:59", days=[5, 6])
    beers = D(11, "$4 drafts", dist=700, start_time="21:00", end_time="02:00")
    out = R.rank([brunchy, beers], late)
    assert out[0]["deal_id"] == beers["deal_id"] and out[1]["rank_tier"] == R.TIER_LATER, [(d["title"], d["rank_tier"]) for d in out]


def test_signup_rewards_and_non_deals_never_lead():
    """Docs said sign-up rewards are the last tier; the tier was only assigned when the ask named an item, so with
    no words they sat in tier 2 and reached #1 (Harlem now, Flushing breakfast, PB)."""
    signup = D(1, "Free burger or chicken sandwich for new My Rewards members with $1 minimum purchase", dist=50, brand="carlsjr",
               scope="brand", start_time=None, end_time=None, tags={"gate": ["app", "loyalty", "min_spend", "new_customer"]})
    tagged = D(2, "Free Chips & Guac on first qualifying purchase", dist=60, brand="chipotle", scope="brand", start_time=None,
               end_time=None, tags={"basis": ["free_with_purchase", "signup_reward"]})
    weak = D(3, "$1 off drafts", dist=1500)
    out = R.rank([signup, tagged, weak], CTX)
    assert [d["deal_id"] for d in out] == [weak["deal_id"]], [(d["title"], d["rank_tier"]) for d in out]
    out = R.rank([signup, tagged], CTX)                                        # nothing else at all: one, in its own tier
    assert len(out) == 1 and out[0]["rank_tier"] == R.TIER_SIGNUP
    r = R.rank_all([signup, tagged, weak], CTX)
    assert not r["chains"] and r["matched_total"] == 1, "sign-ups are not promised by `next` either"
    # catering, an audience, an everyday combo
    cater = D(4, "Catering box lunches for 10: $99", dist=50)
    teachers = D(5, "10% off for teachers", dist=50, start_time=None, end_time=None)
    staff = D(6, "15% off food all day for teachers and staff (school ID)", dist=50, start_time=None, end_time=None)
    vets = D(7, "Veterans Day: 50% off full churrasco for veterans and active duty", dist=50, start_time=None, end_time=None)
    assert R.condition_of(cater) == "for catering or group orders" and R.condition_of(teachers) == "teachers only"
    assert R.condition_of(staff) and R.condition_of(vets) and R.condition_of(D(8, "$5 drafts")) is None
    combo = D(9, "Takeout pepperoni pizza and a can of soda for $16.99", dist=50, start_time=None, end_time=None,
              tags={"basis": ["bundle_price", "days_unstated", "hours_unstated"]})
    limited = D(10, "Monday: wings & draft for $16", dist=50, start_time=None, end_time=None, days=[0],
                tags={"basis": ["bundle_price", "time_limited"]})
    assert R.is_standing(combo) and not R.is_standing(limited) and not R.is_standing(D(11, "$5 drafts", tags={"basis": ["special_price"]}))
    out = R.rank([cater, teachers, combo, weak], {**CTX, "limit": 25})
    assert out[0]["deal_id"] == weak["deal_id"], [(d["title"], d["rank_tier"]) for d in out]
    tiers = {d["deal_id"]: d["rank_tier"] for d in out}
    assert tiers[cater["deal_id"]] == tiers[teachers["deal_id"]] == R.TIER_CONDITIONAL and tiers[combo["deal_id"]] == R.TIER_STANDING


def test_third_party_reports_rank_below_owner_confirmed_and_chains_below_any_local_on_deal():
    """SD round 4: 0 of 10 reported / corroborated deals could be confirmed on the venue's own page; a dead
    "corroborated" row sat at #1-2. And (third tester) a confirmed local happy hour with no prices listed sat below
    a McDonald's offer."""
    ev = [{"kind": "venue_site", "page_confirmed": 0, "host": "joses.example"}, {"kind": "other", "page_confirmed": 1, "host": "blog.example"}]
    corro = D(1, "$5 Estrellas, $5 house margaritas, $18 pitchers", dist=59, trust="corroborated", evidence=ev)
    assert R.trust_kind(corro) == "corroborated" and R.third_party_only(corro)
    assert not R.third_party_only(D(2, "x")) and R.third_party_only(D(3, "x", trust="reported"))
    owner_far = D(4, "$6 drafts, $9 cocktails", dist=734)
    likely_owner = D(5, "Taco Tuesday: half-price tacos", dist=600, start_time="15:00", end_time=None)
    reported_near = D(6, "$3 drafts", dist=40, trust="reported")
    out = R.rank([corro, owner_far, likely_owner, reported_near], CTX)
    assert [d["deal_id"] for d in out[:2]] == [owner_far["deal_id"], likely_owner["deal_id"]], [(d["title"], d["rank_tier"]) for d in out]
    assert {d["deal_id"] for d in out[2:]} == {reported_near["deal_id"], corro["deal_id"]}, "40 m and 59 m away, below 600 and 734 m"
    assert out[0]["rank_tier"] == R.TIER_NOW_NEAR and all(d["rank_tier"] == R.TIER_NOW for d in out[1:])
    assert out[2]["third_party"] and out[2]["why"]["below"] == "deals confirmed on the venue's own site"
    # a confirmed local happy hour with a stated schedule and no prices beats every chain offer; among local deals
    # it follows the ones that state terms
    bare = D(7, "Happy hour specials, dine-in only", dist=216)
    chain = D(8, "$8 Quarter Pounder with Cheese meal", dist=120, brand="mcdonalds", scope="brand", start_time=None, end_time=None,
              venue_extra={"opening_hours": "24/7"})
    priced_far = D(9, "$7 drafts", dist=1400)
    out = R.rank([chain, bare, priced_far], CTX)
    assert [d["deal_id"] for d in out] == [priced_far["deal_id"], bare["deal_id"], chain["deal_id"]], [d["title"] for d in out]
    assert out[1]["terms"] is False and out[2]["chain"] and out[2]["why"]["below"] == "local deals"
    # among chain offers the brand's own page goes before a third-party report (Pizza Hut $3 Tuesday in Moab)
    rep_chain = D(10, "$3 Personal Pan Pizza every Tuesday", dist=100, brand="pizzahut", scope="brand", trust="reported",
                  start_time=None, end_time=None, days=[1], venue_extra={"opening_hours": "Mo-Su 10:00-23:00"})
    own_chain = D(11, "Dave's Single 50% off with code", dist=400, brand="wendys", scope="brand", start_time=None, end_time=None,
                  venue_extra={"opening_hours": "Mo-Su 10:00-23:00"})
    # ... and since round 6 the third-party one is not a row of `deals` at all: it is offered under `chains`
    res = R.rank_all([rep_chain, own_chain], CTX)
    assert [d["deal_id"] for d in res["deals"]] == [own_chain["deal_id"]]
    assert [d["deal_id"] for d in res["chains"]] == [rep_chain["deal_id"]] and res["chains"][0]["third_party"]


def test_distance_orders_every_tier_not_only_the_first():
    """NYC round 4: in 6 cells an on-now deal within 400 m sat below row 8 while deals beyond 800 m were in the first
    eight; Bua (208 m) was row 35 for Thursday happy hour."""
    hedged = dict(start_time="15:00", end_time=None)                           # "likely on": tier 2 whatever the distance
    rows = [D(1, "$1 oysters, $3 drafts", dist=1500, **hedged), D(2, "$2 off draft beer", dist=208, **hedged),
            D(3, "$5 drafts and $3 tacos", dist=900, **hedged), D(4, "$6 drafts", dist=450, **hedged),
            D(5, "$1 oysters, $3 drafts", dist=1250, **hedged), D(6, "$4 drafts", dist=390, **hedged)]
    out = R.rank(rows, {**CTX, "limit": 25})
    assert all(d["rank_tier"] == R.TIER_NOW for d in out)
    bands = [d["venue"]["distance_m"] // R.BAND_M for d in out]
    assert bands == sorted(bands), [(d["title"], d["venue"]["distance_m"]) for d in out]
    assert out[0]["venue"]["distance_m"] in (208, 390) and out[-1]["venue"]["distance_m"] == 1500
    scores = [d["score"] for d in out]
    assert scores == sorted(scores, reverse=True), "the served score still never rises down the list"
    assert out[-1]["why"]["below"] in ("deals within a ten-minute walk", "nearer deals")
    # later-today rows too
    later = [D(10 + i, "$1 oysters, $3 drafts" if dist > 800 else "$6 drafts", dist=dist, start_time="21:00", end_time="23:00")
             for i, dist in enumerate((1400, 300, 1000, 700))]
    out = R.rank(later, {**CTX, "limit": 25})
    assert [d["venue"]["distance_m"] for d in out] == [300, 700, 1000, 1400]


def test_one_business_one_offer_at_serve():
    """Round 4: 11th St. Bar / 11th Street Bar (5 m apart), Crave Fishbar / Crave Sushi Bar (next door), Landshark Bar
    & Grill / 5 O'Clock Somewhere (one address, one happy hour), The Whiskey / The Whiskey Brooklyn (one bar's page
    on two map entries 1.2 km apart), The Bowl with two versions of one happy hour."""
    B = lambda name, lat, lon: R._biz({"name": name, "lat": lat, "lon": lon})    # noqa: E731
    assert R.same_business(B("11th St. Bar", 40.72804, -73.98126), B("11th Street Bar", 40.72808, -73.98123))
    assert R.same_business(B("Crave Fishbar", 40.7551, -73.96861), B("Crave Sushi Bar", 40.75516, -73.96859))
    assert not R.same_business(B("Crave Fishbar", 40.7551, -73.96861), B("Crave Sushi Bar", 40.77159, -73.95607)), "another branch"
    assert not R.same_business(B("The Bar", 40.0, -73.0), B("The Bar Downstairs", 40.0001, -73.0))
    assert not R.same_business(B("Pizza Port", 40.0, -73.0), B("Pizza Hut", 40.0001, -73.0)), "a generic first word never merges"

    def at_venue(i, name, lat, lon, title, dist, **kw):
        d = D(i, title, dist=dist, **kw)
        d["venue"].update(name=name, lat=lat, lon=lon)
        return d
    hh = "Tue-Sun 4-6pm happy hour: $9 margaritas, $8 sangria, $7 20oz drafts, $6 well drinks, $2 off appetizers"
    land = at_venue(1, "Landshark Bar & Grill", 32.70968, -117.15895, hh.replace("appetizers", "select apps"), 10)
    five = at_venue(2, "5 O'Clock Somewhere Rooftop Bar", 32.70957, -117.15879, hh, 25)
    other = at_venue(3, "Lionfish", 32.7101, -117.1590, "$1.50 oysters, $9 hand rolls", 60)
    out = R.rank([land, five, other], {**CTX, "limit": 25})
    assert sorted(d["venue"]["name"] for d in out) == ["Landshark Bar & Grill", "Lionfish"], [d["venue"]["name"] for d in out]
    wh = "Happy hour: $9 beer & shot, $8 well drinks, $8 wine, $19 cheeseburger + beer"
    w1 = at_venue(4, "The Whiskey", 40.71089, -73.95037, wh + ", $12 wings", 626)
    w2 = at_venue(5, "The Whiskey Brooklyn", 40.72103, -73.9567, wh.replace("drinks", "drink"), 1400)
    w3 = at_venue(6, "The Whiskey Brooklyn", 40.72103, -73.9567, "Sunday specials: $8 pickleback, $12 wings", 1400, days=[1])
    out = R.rank([w1, w2], {**CTX, "limit": 25})
    assert [d["venue"]["name"] for d in out] == ["The Whiskey"], "the same offer under a name plus a suffix: one row"
    assert len(R.rank([w1, w3], {**CTX, "limit": 25})) == 2, "a different offer at the other map entry stays"
    # two versions of one happy hour at ONE venue: the one confirmed on the venue's page is kept
    conf = D(7, "Happy hour daily 3-6pm: $2 off ramen & izakaya, $5 sake/wine/drafts", venue="bowl", start_time="15:00", end_time="18:00",
             deal_type="happy_hour")
    rep = D(8, "Daily noon-6pm: $5 all drafts, Sapporo pints, $2 off wine, sake and izakaya plates", venue="bowl", start_time="12:00",
            end_time="18:00", trust="reported")
    wed = D(9, "$3.50 Sapporo pints all day Wednesday", venue="bowl", start_time=None, end_time=None, days=[2])
    assert R._superseded([conf, rep, wed]) == {rep["deal_id"]}
    r = R.rank_all([conf, rep, wed], {**CTX, "focus": {"venues": {"bowl"}, "brand": None}})
    assert [d["deal_id"] for d in r["deals"]] == [conf["deal_id"], wed["deal_id"]]
    assert R._superseded([rep, wed]) == set(), "with no confirmed version the reported one is all there is"
    # (2026-11-23, Le Coq) both read on the owner's page (trust confirmed), but only one is confirmed by the serving
    # tier: the stated copy with other hours gives way; a stated row on other hours or days stays
    late = D(10, "Late-night happy hour 8:30-11:30pm Fri & Sat", venue="coq", start_time="20:30", end_time="23:30",
             days=[4, 5], deal_type="happy_hour", serve_tier="confirmed")
    copy = D(11, "Happy hour: $20 happy meal, $15 burgers, $7 beer", venue="coq", start_time="22:00", end_time="23:30",
             days=[4, 5], deal_type="happy_hour", serve_tier="stated", price=20.0)
    early = D(12, "Happy hour: $20 happy meal, $15 burgers, $7 beer", venue="coq", start_time="17:00", end_time="18:00",
              days=[4, 5], deal_type="happy_hour", serve_tier="stated", price=20.0)
    assert R._superseded([late, copy, early]) == {copy["deal_id"]}
    assert R._superseded([copy, early]) == set(), "two stated rows: neither is firmer"
    # (review of #63, The Dawson 39, panel p1-032) a confirmed Monday-only happy hour supersedes a stated copy only on
    # days it covers: the stated Mon-Fri 12-7pm happy hour is the venue's only row Tuesday to Friday and stays
    mon = D(13, "Monday happy hour 3-7pm: $6 drafts", venue="dawson", start_time="15:00", end_time="19:00", days=[0],
            deal_type="happy_hour", serve_tier="confirmed")
    wk = D(14, "Happy hour 12-7pm: $7 drafts, $9 wine", venue="dawson", start_time="12:00", end_time="19:00",
           days=[0, 1, 2, 3, 4], deal_type="happy_hour", serve_tier="stated")
    assert R._superseded([mon, wk]) == set(), "the stated row covers days the confirmed one does not"
    mon_only = D(15, "Happy hour 12-7pm: $7 drafts, $9 wine", venue="dawson", start_time="12:00", end_time="19:00",
                 days=[0], deal_type="happy_hour", serve_tier="stated")
    assert R._superseded([mon, mon_only]) == {mon_only["deal_id"]}, "on the confirmed row's own day it still gives way"
    allweek = D(16, "Happy hour daily 3-7pm: $6 drafts", venue="dawson", start_time="15:00", end_time="19:00",
                deal_type="happy_hour", serve_tier="confirmed")
    assert R._superseded([allweek, wk]) == {wk["deal_id"]}, "a confirmed every-day row covers the weekdays"


def test_a_client_that_has_seen_everything_on_gets_it_first_then_what_starts_later():
    """Thin inventory with client=. Round 6 pulled never-shown later-today and tomorrow rows ahead of the deals on
    now ("Nothing new is on right now. New for later: ..."); in the seed-6 run that read as "nothing is on" while the
    rows below were on at the asked time, and put another day's row at the head (2026-11-19). Now: what is on, marked
    shown_before, then what starts later today; another day's row only when nothing is on or coming today."""
    now = CTX["now"]
    on = [D(i, f"${i + 3} drafts", dist=100 * i) for i in (1, 2, 3)]
    later = D(10, "$1 oysters", dist=500, start_time="20:00", end_time="22:00")
    tomorrow = D(11, "$2 tacos", dist=300, days=[2])
    seen = {d["deal_id"]: {"n": 1, "last_shown": now.isoformat()} for d in on}
    menu = D(13, "Everyday value menu: $5 meal deal", dist=200, brand="burgerchain", scope="brand", start_time=None, end_time=None,
             venue_extra={"opening_hours": "24/7"})
    out = R.rank(on + [later, tomorrow, menu], {**CTX, "seen": seen, "limit": 25})
    assert [d["deal_id"] for d in out[:3]] == [d["deal_id"] for d in on] and all(d["shown_before"] for d in out[:3]), \
        [(d["title"], d["rank_tier"]) for d in out]
    assert out[3]["deal_id"] == later["deal_id"] and not out[3]["shown_before"], [(d["title"], d["rank_tier"]) for d in out]
    assert tomorrow["deal_id"] not in [d["deal_id"] for d in out], "another day's row: only when nothing is on today"
    tiers = [d["rank_tier"] for d in out]
    assert tiers == sorted(tiers) and tiers[:3] == [R.TIER_SHOWN] * 3, "rank_tier never goes back up"
    assert not any("new_to_you" in d for d in out)
    # something new IS on: the old order (new on-now first, shown after), no later rows pulled up
    fresh = D(12, "$5 drafts and $3 tacos", dist=700)
    out = R.rank(on + [later, fresh], {**CTX, "seen": seen, "limit": 25})
    assert out[0]["deal_id"] == fresh["deal_id"] and [d["rank_tier"] for d in out[1:4]] == [R.TIER_SHOWN] * 3


# ------------------------------------------------------------------ round 6

def test_day_words_follow_the_moment_asked_about_never_the_readers_clock():
    """Round 5: asked (on Tuesday) about Wednesday 01:20, "today" meant Tuesday and a 2am start 40 minutes away read
    "tomorrow 2-4am"; at Wednesday 00:30 a later_today row read "tomorrow 3-6pm"."""
    reader = at(10)                                   # Tuesday 10:00
    wed = TUE + timedelta(days=1)
    late = {"title": "Late night", "start_time": "22:00", "end_time": "02:00"}
    small = {"title": "After hours", "start_time": "02:00", "end_time": "04:00"}
    hh = {"title": "Happy hour", "start_time": "15:00", "end_time": "18:00"}
    s = R.time_status(late, None, at(1, 20, day=wed), reader)["shown"]
    assert s == {"status": "on_then", "minutes": None, "text": "on then, Tue 10pm-2am"}, s
    s = R.time_status(small, None, at(1, 20, day=wed), reader)["shown"]
    assert s["status"] == "starts_soon" and s["text"] == "Wed 2-4am", s
    s = R.time_status(hh, None, at(0, 30, day=wed), reader)["shown"]
    assert s["status"] == "later_today" and s["text"] == "Wed 3-6pm", s
    for row in (late, small, hh):
        for h, m in ((0, 30), (1, 20), (8, 0), (23, 30)):
            t = R.time_status(row, None, at(h, m, day=wed), reader)["shown"]["text"]
            assert "today" not in t and "tomorrow" not in t and "yesterday" not in t, (row["title"], h, t)
    # the reader's own clock is the asked moment (no `when`): the small hours are the tail of the evening before
    s = R.time_status(hh, None, at(0, 30, day=wed))
    assert s["status"] == "later_today" and s["text"] == "later today 3-6pm", s
    assert R.time_status(late, None, at(0, 30, day=wed))["text"] == "on now until 2am"
    assert R.time_status(small, None, at(1, 20, day=wed))["text"] == "starts at 2am, until 4am"
    assert R.time_status(small, None, at(0, 10, day=wed))["text"] == "tonight 2-4am"
    thu = {"title": "Thursday night", "days": [3], "start_time": "17:00", "end_time": "20:00"}
    assert R.time_status(thu, None, at(0, 30, day=wed))["text"] == "Thu 5-8pm", "not 'tomorrow' at half past midnight"
    assert R.time_status(thu, None, at(12, day=wed))["text"] == "tomorrow 5-8pm"
    # asked about later the same night, from the same date: "tonight", never "yesterday"
    s = R.time_status(late, None, at(1, 20, day=wed), at(0, 10, day=wed))["shown"]
    assert s["text"] == "on then, tonight 10pm-2am", s
    # hours not listed, on since the evening before: no day name at all
    chain = {"title": "$10.99 pizzas", "scope": "brand", "tags": {"basis": ["hours_unstated"], "daypart": ["lunch", "dinner", "late_night"]}}
    s = R.time_status(chain, {"opening_hours": "Mo-Su 10:00-02:00", "brand_key": "dominos"}, at(1, 20, day=wed), reader)
    assert s["shown"]["text"] == "every day, hours not listed", s["shown"]
    # (2026-11-18) an every-day offer with no hours, asked about a Friday: "every day", never the bare "Fri" that read
    # as "Fridays only" (IHOP's Breakfast Faves Combo); a one-day offer keeps its day
    combo = {"title": "Breakfast Faves Combo $7", "scope": "brand", "tags": {"basis": ["hours_unstated"], "daypart": ["breakfast"]}}
    fri = TUE + timedelta(days=3)
    s = R.time_status(combo, {"opening_hours": "Mo-Su 07:00-22:00", "brand_key": "ihop"}, at(9, day=fri), reader)["shown"]
    assert s["text"] == "every day, breakfast hours", s
    s = R.time_status(dict(combo, days=[4]), {"opening_hours": "Mo-Su 07:00-22:00", "brand_key": "ihop"}, at(9, day=fri),
                      reader)["shown"]
    assert s["text"] == "Fri, breakfast hours", s
    staple = {"title": "$1.15 house blend coffee", "start_time": "00:00", "end_time": "23:59"}
    s = R.time_status(staple, None, at(9, day=fri), reader)["shown"]
    assert s["text"] == "on then, every day, all day", s


def test_the_opening_time_is_said_when_it_is_what_starts_the_window():
    """Round 5: "today all day" at U31 (opens 5pm), La Doña (noon), Riki Sushi (4pm); "today until 6pm" at Starr
    Hill (opens 4pm) and Wine on High (opens 2pm)."""
    u31 = {"opening_hours": "Mo-Fr 17:00-02:00; Sa-Su 14:00-02:00", "amenity": "bar"}
    allday = {"title": "$4 wells and $5 drafts, Sunday-Thursday all day (happy hour)", "days": [0, 1, 2, 3, 6]}
    s = R.time_status(allday, u31, at(12, 15))
    assert s["status"] == "later_today" and s["text"] == "today from 5pm (when it opens)", s
    assert R.time_status(allday, u31, at(16))["text"] == "today from 5pm (when it opens)"        # starts_soon keeps the words
    assert R.time_status(allday, u31, at(18))["text"] == "on now until 2am"
    assert R.time_status(allday, u31, at(12, 15), at(9))["shown"]["text"] == "today from 5pm (when it opens)"
    assert R.time_status(allday, u31, at(12, 15), at(9) - timedelta(days=1))["shown"]["text"] == "Tue from 5pm (when it opens)"
    assert R.schedule_text(allday) == "Sun-Thu all day", "the deal's own schedule is still said"
    starr = {"opening_hours": "Mo-We 16:00-21:00; Th 16:00-22:00; Fr-Sa 12:00-23:00; Su 12:00-20:00"}
    until = {"title": "$1 off all beers at weekday happy hour until 6pm", "days": [0, 1, 2, 3, 4], "end_time": "18:00"}
    s = R.time_status(until, starr, at(12, 30))
    assert s["status"] == "later_today" and s["text"] == "today from 4pm (when it opens) until 6pm", s
    assert R.time_status(until, starr, at(15))["text"] == "starts at 4pm (when it opens), until 6pm"
    assert R.time_status(until, starr, at(17))["text"] == "on now until 6pm"
    # a start that is NOT the venue opening is never called one: open since morning, the menu starts the deal at 11
    diner = {"opening_hours": "Mo-Su 07:00-23:00", "amenity": "bar"}
    assert R.time_status({"title": "$7 burger all day", "days": [1]}, diner, at(8))["text"] == "today from 11am"
    # round the clock: nothing "opens"
    s = R.time_status({"title": "$4 breakfast meal", "end_time": "10:30"}, {"opening_hours": "24/7"}, at(22))
    assert s["text"] == "tomorrow until 10:30am", s
    # opening hours not known: no start is promised
    assert R.time_status(allday, {"amenity": "bar"}, at(12, 15))["text"] == "today all day"


def test_a_window_confirmed_on_the_venues_page_stands_against_map_hours_and_is_hedged():
    """Round 5: OTB "5-6pm" (its page: 4-6pm), Birds of a Feather "noon-3pm" (12-4:30), Docks "3-4pm" (3-7pm): the
    map's opening hours cut a window the venue's own page states. Site-read hours still cut it."""
    hh = {"title": "$9 half-dozen oysters, $10 spritz", "days": [0, 1, 2, 3, 4], "start_time": "16:00", "end_time": "18:00",
          "trust": "confirmed"}
    map_hours = {"opening_hours": "Mo-Th 17:00-02:00; Fr 17:00-04:00; Sa 14:00-04:00; Su 14:00-02:00"}
    s = R.time_status(hh, map_hours, at(12))
    assert s["status"] == "later_today" and s["text"] == "today 4-6pm", s
    s = R.time_status(hh, map_hours, at(16, 30))
    assert s["status"] == "on_now" and s["certainty"] == "likely" and s["text"] == "4-6pm; the listed opening hours differ", s
    s = R.time_status(hh, map_hours, at(15))
    assert s["status"] == "starts_soon" and s["certainty"] == "likely" and s["text"].endswith("the listed opening hours differ"), s
    s = R.time_status(hh, map_hours, at(17, 30))                     # both agree now: asserted
    assert s["status"] == "on_now" and s["certainty"] == "stated" and s["text"] == "ends in 30 min", s
    row = R.rank([D(1, hh["title"], dist=100, days=hh["days"], start_time="16:00", end_time="18:00", venue_extra=map_hours)],
                 {"now": at(16, 30)})[0]
    assert row["rank_tier"] == R.TIER_NOW and row["when"]["hedged"], "hedged: never tier 1"
    # hours read off the venue's own site: the window is cut, as before
    site = {**map_hours, "hours_src": "site"}
    s = R.time_status(hh, site, at(16, 30))
    assert s["status"] == "starts_soon" and s["text"] == "starts at 5pm, until 6pm" and s["certainty"] == "stated", s
    assert R.time_status(hh, site, at(12))["text"] == "today 5-6pm"
    # a deal only a third party reports is cut by the map's hours too
    assert R.time_status({**hh, "trust": "reported"}, map_hours, at(12))["text"] == "today 5-6pm"
    # a closed day on the map against a confirmed window: hedged, not hidden; a venue mapped closed all week is shut
    docks = {"opening_hours": "Mo-Fr 11:30-16:00"}
    daily = {"title": "Happy hour 3pm-7pm all week at the bar", "start_time": "15:00", "end_time": "19:00", "trust": "confirmed"}
    s = R.time_status(daily, docks, at(17, 30))
    assert s["status"] == "on_now" and s["text"] == "3-7pm; the listed opening hours differ", s
    assert R.time_status(daily, docks, at(15, 30))["text"] == "on now until 7pm"
    assert R.time_status(daily, {"opening_hours": "Mo-Su off"}, at(17, 30)) is None


def test_an_end_only_window_confirmed_on_the_page_is_on_near_its_end():
    """Round 5: Bua (208 m, "happy hour till 7pm" on its own site) sat at row 28 as "likely on"."""
    till7 = D(1, "$5 drafts, $6 wine till 7pm", dist=208, start_time=None, end_time="19:00", days=[0, 1, 2, 3, 4])
    row = R.rank([till7], {"now": at(17, 30)})[0]
    assert row["rank_tier"] == R.TIER_NOW_NEAR and row["when"]["text"] == "on now until 7pm" and not row["when"].get("hedged"), row["when"]
    early = R.rank([till7], {"now": at(15)})[0]                      # the start is still a guess four hours out
    assert early["when"].get("hedged") and early["rank_tier"] == R.TIER_NOW, early["when"]
    rep = R.rank([{**till7, "trust": "reported"}], {"now": at(17, 30)})[0]
    assert rep["when"].get("hedged") and rep["rank_tier"] == R.TIER_NOW, "a third party's 'until 7pm' stays hedged"


def test_after_midnight_and_before_mid_morning_a_guess_never_leads():
    """Round 5: hedged "likely on" rows were #1 at closed venues: Horny Ram and Domino's at Wed 01:20, Lost Lake at
    00:30, British Bulldog at 01:25, Margon at 08:00."""
    wed = TUE + timedelta(days=1)
    guess = D(1, "$3.25 drafts and wells", dist=150, start_time="22:00", end_time=None,                  # "from 10pm": end not listed
              venue_extra={"opening_hours": "Mo-Su 16:00-02:00"})                                          # (the map says open; Lost Lake)
    chain = D(2, "Dave's Single 50% off with code", dist=300, brand="wendys", scope="brand", start_time=None, end_time=None,
              tags={"basis": ["hours_unstated", "percent_off"], "daypart": ["lunch", "dinner", "late_night"]},
              venue_extra={"opening_hours": "Mo-Su 10:00-02:00"})
    later = [D(10 + i, f"${5 + i} drafts", dist=200 + 50 * i, start_time="15:00", end_time="18:00") for i in range(4)]
    for h, m in ((0, 30), (1, 20)):
        out = R.rank([guess, chain] + later, {"now": at(h, m, day=wed), "limit": 25})
        assert [d["when"]["status"] for d in out[:2]] == ["later_today", "later_today"], [(d["title"], d["when"]) for d in out]
        assert {out[2]["deal_id"], out[3]["deal_id"]} == {guess["deal_id"], chain["deal_id"]}, "then what MAY be on"
        assert out[2]["deal_id"] == guess["deal_id"] and out[2]["when"]["hedged"] and "on now" not in out[2]["when"]["text"]
        assert all(d["rank_tier"] == R.TIER_LATER for d in out) and "guess" in out[2]["why"]["below"]
        scores = [d["score"] for d in out]
        assert scores == sorted(scores, reverse=True), "scores never rise inside a tier"
    # a deal that states its window at a venue whose hours say it is open is certain, and leads
    sure = D(3, "$4 drafts", dist=600, start_time="22:00", end_time="02:00", venue_extra={"opening_hours": "Mo-Su 16:00-03:00"})
    out = R.rank([guess, chain, sure] + later, {"now": at(0, 30, day=wed), "limit": 25})
    assert out[0]["deal_id"] == sure["deal_id"] and out[0]["rank_tier"] == R.TIER_NOW_NEAR
    # 8am: a "hours not listed" row at a cafe does not lead either; at 5pm the same kind of row is tier 2 as before
    cafe = D(4, "$1 off any smoothie", dist=100, start_time=None, end_time=None, tags={"basis": ["hours_unstated", "amount_off"], "daypart": ["breakfast", "lunch"]},
             venue_extra={"amenity": "cafe"})
    out = R.rank([cafe] + later, {"now": at(8), "limit": 25})
    assert out[0]["when"]["status"] == "later_today" and cafe["deal_id"] in [d["deal_id"] for d in out[1:]]
    assert R.rank([guess], {"now": at(23), "limit": 25})[0]["rank_tier"] == R.TIER_NOW, "before midnight: unchanged"
    # a champagne-and-orange-juice kit is a brunch deal: not "on" at 23:30 on a Saturday
    sat = TUE + timedelta(days=4)
    kit = {"title": "$20 bottle of champagne or prosecco with fresh-squeezed orange juice", "days": [5, 6],
           "tags": {"basis": ["hours_unstated"]}}
    assert R.time_status(kit, {"amenity": "bar"}, at(23, 30, day=sat))["status"] != "on_now"


def test_third_party_chain_offers_and_delivery_promos_are_options_not_rows():
    """Round 5: one "reported" McDonald's $4 breakfast row led 9 of 17 points at 8am; a Chipotle "$0 delivery fee"
    led a walk-up ask."""
    mcd = D(1, "$4 breakfast meal: Sausage McMuffin, hash browns, small coffee", dist=150, brand="mcdonalds", scope="brand",
            trust="reported", start_time=None, end_time="10:30", venue_extra={"opening_hours": "24/7"})
    later = D(2, "$5 drafts", dist=200, start_time="15:00", end_time="18:00")
    res = R.rank_all([mcd, later], {"now": at(8)})
    assert [d["deal_id"] for d in res["deals"]] == [later["deal_id"]] and [d["deal_id"] for d in res["chains"]] == [mcd["deal_id"]]
    own = {**mcd, "trust": "confirmed"}                               # the brand's own page confirms it: a row, as before
    res = R.rank_all([own, later], {"now": at(8)})
    assert res["deals"][0]["deal_id"] == own["deal_id"] and res["deals"][0]["chain"]
    fee = D(3, "$0 delivery fee on Smoked Brisket orders ($10 min) via app", dist=100, brand="chipotle", scope="brand",
            start_time=None, end_time=None, venue_extra={"opening_hours": "Mo-Su 10:00-23:00"})
    res = R.rank_all([fee, later], CTX)
    assert fee["deal_id"] not in [d["deal_id"] for d in res["deals"]]
    assert res["chains"][0]["deal_id"] == fee["deal_id"] and res["chains"][0]["note"] == "delivery promo"
    local_fee = D(4, "Free delivery on orders over $20", dist=50)
    priced = D(5, "$6 drafts", dist=700)
    out = R.rank([local_fee, priced], CTX)
    assert out[0]["deal_id"] == priced["deal_id"] and out[1]["note"] == "delivery promo"


def test_a_chains_branch_is_flagged_and_follows_independent_venues_of_its_group():
    """Round 5: Chuck E. Cheese, Einstein Bros, Bareburger, BJ's ... were not flagged; Chuck E. Cheese was #1."""
    hedged = dict(start_time="15:00", end_time=None)
    branch = D(1, "Topping Tuesday: buy one large pizza, get one 50% off", dist=100, brand="chuck e cheese", **hedged)
    by_data = D(2, "$5 burgers", dist=150, venue_extra={"branch_of": "bareburger"}, **hedged)
    indie = D(3, "$6 drafts", dist=600, **hedged)
    res = R.rank_all([branch, by_data, indie], CTX)
    out = res["deals"]
    assert out[0]["deal_id"] == indie["deal_id"] and out[1]["why"]["below"] == "deals at independent venues", [(d["title"], d["why"]) for d in out]
    assert out[1]["chain_venue"] and out[2]["chain_venue"] and not out[0]["chain_venue"] and not out[1]["chain"]
    assert res["local_known"] == 1 and res["local_any"] == 1, "a branch's deal is not a local deal"
    sure = R.rank([D(4, "$5 drafts at the bar", dist=100, brand="bjs")], CTX)[0]
    assert sure["rank_tier"] == R.TIER_NOW_NEAR and sure["chain_venue"], "a certain walk-in deal at a branch keeps tier 1"


def test_a_signup_reward_never_follows_repeat_rows_on_a_later_page():
    """Round 5: a tier-9 Sweetgreen rewards row came after tier-10 rows."""
    a = D(1, "$5 drafts", venue="node/77", dist=100)
    b = D(2, "$6 wine", venue="node/77", dist=100, start_time="17:00", end_time="21:00")
    reward = D(3, "Free side for new rewards members", dist=300, brand="sweetgreen", scope="brand", tags={"gate": ["new_customer"]},
               start_time=None, end_time=None, venue_extra={"opening_hours": "24/7"})
    first = R.rank_all([a, b, reward], {**CTX, "limit": 25})["deals"]
    assert len(first) == 1 and first[0]["rank_tier"] == R.TIER_NOW_NEAR, "one row per venue; no reward beside a real deal"
    page2 = R.rank_all([a, b, reward], {**CTX, "exclude": [first[0]["deal_id"]], "limit": 25})["deals"]
    assert [d["rank_tier"] for d in page2] == [R.TIER_REPEAT], [(d["title"], d["rank_tier"]) for d in page2]
    page3 = R.rank_all([a, b, reward], {**CTX, "exclude": [a["deal_id"], b["deal_id"]], "limit": 25})["deals"]
    assert page3 == [], "the reward is served only when nothing else answered the ask on any page"
    only = R.rank_all([reward], {**CTX, "limit": 25})["deals"]
    assert [d["rank_tier"] for d in only] == [R.TIER_SIGNUP]


def test_round6_item_matching():
    from dealfinder.atlas import intent as I
    now = CTX["now"]
    ask = lambda q: I.parse(q, now)  # noqa: E731
    # "pie slice" is not pizza; a title that gives Monday to pizza and Tuesday to pasta is not a pizza deal on Tuesday
    ribs = D(1, "Tuesday rib day: two ribs with sides, roll, soup and pie slice for $17.49", days=[1])
    assert not R.match_detail(ribs, ask("pizza"), now)["matched"]
    nights = D(2, "Monday pizza night and Tuesday pasta", days=[0, 1])
    assert not R.match_detail(nights, ask("pizza"), now)["matched"] and R.match_detail(nights, ask("pasta"), now)["matched"]
    assert R.match_detail(nights, ask("pizza"), now - timedelta(days=1))["matched"], "on Monday it is"
    assert R.item_days("Monday pizza night and Tuesday pasta", I.pattern_for("pizza")) == {0}
    assert R.item_days("$10 pizza and a beer on Tuesdays", I.pattern_for("pizza")) is None
    # a clause that is only a schedule ("every day", "Mon-Fri 4-7pm") is not another thing on another day: the
    # "Tuesday" word does not hide an every-day taco deal on a Thursday (suite failed on 2026-11-12, a Thursday)
    tacos = "$2 street tacos all day Tuesday-style, every day"
    assert R.item_days(tacos, I.pattern_for("taco")) is None
    assert R.item_days("Taco Tuesday $2 tacos, Mon-Fri 4-7pm", I.pattern_for("taco")) is None
    assert R.item_days("Monday pizza night, wings every day", I.pattern_for("pizza")) == {0}
    thu = datetime(2026, 11, 12, 17, 0)                # a Thursday, pinned
    assert R.match_detail(D(5, tacos), ask("tacos"), thu)["matched"]
    assert R.match_detail(D(3, "$4 slice and a soda"), ask("pizza"), now)["matched"]
    # a venue match is a FOOD deal: not a drinks list with one food-ish word, at a cafe or anywhere else
    cafe = {"amenity": "cafe", "cuisine": "coffee_shop;vietnamese", "name": "390 Social", "distance_m": 300, "venue_id": "node/9"}
    hh = D(4, "Happy hour: $29 martini combo, $7 beer, $10 wine, $11-$13 cocktails", venue_extra=cafe)
    assert not R.match_detail(hh, ask("coffee"), now)["matched"]
    # the map's THIRD cuisine value does not make a pizzeria a coffee place; a Sichuan place is not a dumpling house
    pizzeria = {"cuisine": "pizza;pastry;coffee_shop", "name": "Numero 28 Pizza"}
    assert not R.venue_is(pizzeria, "coffee", I.pattern_for("coffee")) and R.venue_is(pizzeria, "pizza", I.pattern_for("pizza"))
    assert not R.venue_is({"cuisine": "chinese", "name": "Birds of a Feather"}, "dumpling", I.pattern_for("dumpling"))
    assert R.venue_is({"cuisine": "japanese;sushi", "name": "Fushimi"}, "sushi", I.pattern_for("sushi"))
    # a place NAMED for the asked thing whose deal is about something else: not a match, but offered under `also`
    riki = D(5, "Nigori + Sapporo: buy 1 nigori, get 1 Sapporo 50% off", venue_extra={"name": "Riki Sushi", "cuisine": "sushi"})
    md = R.match_detail(riki, ask("sushi"), now)
    assert not md["matched"] and md["near"] and md["note"] == "a sushi place; this deal is not on sushi", md
    res = R.rank_all([riki], {"now": now, "intent": ask("sushi")})
    assert res["deals"] == [] and [d["deal_id"] for d in res["also"]] == [riki["deal_id"]]
    # "kids eat free" and "free rice with an entree" are not an under-$6 lunch
    kids = D(6, "Kids eat free Sat & Sun: 1 free kids box per wrap, box or plate", items=[{"name": "kids box", "price": 0}],
             start_time="11:00", end_time="15:00", tags={"daypart": ["lunch"], "category": ["food"]})
    assert not R.match_detail(kids, ask("lunch under $6"), now)["matched"]
    # ingest's basis=no_prices: a real schedule with no price is a row without terms (never tier 1, after priced rows)
    bare = D(7, "Happy hour 3-6pm", dist=100, tags={"basis": ["no_prices", "special_price"]})
    priced = D(8, "$6 drafts", dist=700)
    out = R.rank([bare, priced], CTX)
    assert out[0]["deal_id"] == priced["deal_id"] and out[1]["terms"] is False and out[1]["rank_tier"] == R.TIER_NOW
    # a weak saving follows a real one inside walking distance, however near it is
    weak = D(9, "$17 Cubano or chicken sandwich", dist=100, start_time="15:00", end_time=None)
    real = D(10, "Half off bottles of wine", dist=700, start_time="15:00", end_time=None)
    out = R.rank([weak, real], CTX)
    assert out[0]["deal_id"] == real["deal_id"] and out[1]["why"]["below"] == "deals with a real saving", out[1]["why"]


# ------------------------------------------------------------------ find mode (round 7)

def _find(rows, q, now):
    from dealfinder.atlas import intent as I
    return R.rank_find(rows, {"now": now, "intent": I.parse(q, now)})


def test_round7_mode_of_asks():
    from dealfinder.atlas import intent as I
    now = CTX["now"]
    find = ["burritos near me", "pizza", "slice", "coffee", "bubble tea", "chicken sandwich", "breakfast", "brunch",
            "lunch under $12", "cheap eats", "dessert", "something quick for lunch", "order online lunch deal",
            "delivery deal", "pickup deal", "BOGO", "free pizza"]
    best = ["", "happy hour", "drinks", "cheap beer", "wine", "margaritas", "oysters", "late night food", "espresso martini"]
    for q in find:
        assert I.parse(q, now)["mode"] == "find", q
    for q in best:
        assert I.parse(q, now)["mode"] == "best", q
    p = I.parse("chicken sandwich", now)
    assert p["items"] == ["chicken sandwich"]
    assert I.parse("bubble tea", now)["items"] == ["boba"] and I.parse("bubble tea", now)["leftover"] == ""
    p = I.parse("order online lunch deal", now)
    assert p["channels"] == ["online"] and p["meal"] == "lunch" and p["leftover"] == ""
    assert I.parse("delivery deal", now)["leftover"] == "" and I.parse("BOGO", now)["deal_types"] == ["bogo"]
    assert I.parse("something quick for lunch", now)["quick"] and not I.parse("lunch", now)["quick"]
    assert R.find_mode({"items": ["pint"]}) is False and R.find_mode({"items": ["burrito"]}) is True


def test_a_stretch_of_days_matches_what_is_on_within_it():
    """(2026-12-22, second review) "brunch this weekend" was read as Saturday midday and lost Sunday's brunches; "happy
    hour this week" as now, and lost Thursday's."""
    from dealfinder.atlas import intent as I
    now = datetime(2026, 11, 10, 13, 0, tzinfo=NY)                     # a Tuesday
    ids = lambda r: {int(d["deal_id"], 16) for d in r["deals"]}  # noqa: E731
    br = lambda i, day: D(i, "$15 brunch plate", days=[day], start_time="10:00", end_time="14:00",  # noqa: E731
                          tags={"daypart": ["brunch"]})
    r = R.rank_find([br(1, 5), br(2, 6), br(3, 2)], {"now": I.parse("brunch this weekend", now)["when"].replace(tzinfo=NY),
                                                     "ref_now": now, "intent": I.parse("brunch this weekend", now)})
    assert ids(r) == {1, 2}, ids(r)
    assert {d["when"]["text"][:12] for d in r["deals"]} == {"on then, Sat", "on then, Sun"}, [d["when"] for d in r["deals"]]
    allday = D(9, "$5 tacos", days=[6], start_time=None, end_time=None)
    r = R.rank_all([allday], {"now": datetime(2026, 11, 14, 12, 30, tzinfo=NY), "ref_now": now, "intent": I.parse("deals this weekend", now)})
    assert [d["at_status"] for d in r["deals"]] == ["on_now"] and r["deals"][0]["rank_tier"] < R.TIER_LATER, r["deals"]
    hh = [D(i, "$5 drafts", days=[d]) for i, d in ((1, 1), (2, 3), (3, 6), (4, 0))]
    for q, want in {"happy hour this week": {1, 2, 3}, "happy hour thursday or friday": {2}, "happy hour tomorrow": set(),
                    "happy hour": {1}}.items():
        p = I.parse(q, now)
        r = R.rank_all(hh, {"now": (p["when"] or now).replace(tzinfo=NY), "ref_now": now, "intent": p})
        got = {int(d["deal_id"], 16) for d in r["deals"] if d["at_status"] != "other_day"}
        assert got == want, (q, got)
    assert I.parse("happy hour thursday 5pm", now)["span"] is None and I.parse("thursday night", now)["span"] is None


def test_tonight_is_the_evening_not_seven_oclock():
    """(2026-12-22, third review) "tonight" was asked about at 19:00 and lost today's 4-7pm happy hours."""
    from dealfinder.atlas import intent as I
    rows = [D(1, "$5 drafts", days=[1], start_time="16:00", end_time="18:30"), D(2, "Happy hour: $4 drafts", days=[1], start_time="21:00", end_time="23:00"),
            D(3, "$3 drafts", days=[1], start_time="14:00", end_time="17:00"), D(4, "$2 drafts", days=[2])]

    def on(q, now):
        p = I.parse(q, now)
        r = R.rank_all(rows, {"now": (p["when"] or now).replace(tzinfo=NY), "ref_now": now, "intent": p})
        return {int(d["deal_id"], 16): d["at_status"] for d in r["deals"] if d["at_status"] != "other_day"}
    noon = datetime(2026, 11, 10, 13, 0, tzinfo=NY)                    # a Tuesday
    assert on("happy hour tonight", noon) == {1: "on_now", 2: "on_now"}
    assert 1 not in on("happy hour late tonight", noon)
    for q, evening in (("small plates tonight", True), ("hot chocolate tonight", True), ("later tonight", False), ("late night food tonight", False)):
        assert bool(I.parse(q, noon)["span"]) is evening, q
    # said after midnight it is the night still going on: now, and nothing of the coming evening is said to be on
    late = I.parse("happy hour tonight", datetime(2026, 11, 11, 0, 30, tzinfo=NY))
    assert late["when"] is None and late["span"] is None
    assert I.parse("tacos tonight", datetime(2026, 11, 10, 6, 0, tzinfo=NY))["when"].hour == 19


def test_a_chain_happy_hour_without_hours_takes_no_slot():
    """(2026-12-22) it is offered apart, so it leaves its slot to a chain deal that answers."""
    now = datetime(2026, 11, 10, 17, 30, tzinfo=NY)
    c = lambda i, t, **kw: D(i, t, scope="brand", brand=f"b{i}", days=None, start_time=None, end_time=None,  # noqa: E731
                             venue_extra={"name": f"Chain {i}"}, dist=300 + i, deal_type="special", **kw)
    rows = [c(i, f"$8 burger meal number {i}", hh_alt="a chain happy hour") for i in range(1, 9)] + \
        [c(i, f"$9 burger meal number {i}") for i in range(20, 30)]
    r = R.rank_all(rows, {"now": now, "intent": {}, "when_asked": True, "area_locals": 20})
    assert len(r["deals"]) == R.CHAIN_FILL_TO and not any(d.get("hh_alt") for d in r["deals"]) and len(r["hh_vary"]) == 8


def test_hours_that_start_again_the_same_day_count():
    """(2026-12-22) "Mon-Fri 3-6pm and 9pm until close", stored 3-6pm: at 7pm it is on again at 9, not tomorrow."""
    d = D(1, "Happy hour: $6 beer, $8 appetizers", start_time="15:00", end_time="18:00", summary="Mon–Fri 3–6pm and 9pm until close: $6 beer")
    at7, at10 = (datetime(2026, 11, 10, h, 0, tzinfo=NY) for h in (19, 22))
    assert R.time_status(d, None, at7)["status"] == "later_today" and "9pm" in R.time_status(d, None, at7)["text"]
    assert R.time_status(d, None, at10)["status"] == "on_now"
    for words in ("Mon-Thu 3-6pm, Fri-Sat 9pm-close", "Mon-Fri 3-6pm; kitchen open 9pm-close", "3-6pm"):
        assert R.time_status({**d, "summary": words, "title": "$6 beer"}, None, at7)["status"] == "other_day", words
    r = R.rank_all([d, D(2, "Happy hour: $5 wine", start_time="18:00", end_time="20:00")],
                   {"now": at7, "intent": {"dayparts": ["happy_hour"], "daypart_source": "text"}})
    assert len(r["deals"]) == 2 and r["other_day"] == []


def test_a_short_happy_hour_page_offers_other_chain_deals_apart_and_more_of_later():
    now = datetime(2026, 11, 10, 17, 30, tzinfo=NY)
    hh = {"now": now, "intent": {"dayparts": ["happy_hour"], "daypart_source": "text"}, "area_locals": 400}
    chain = lambda i, n, **kw: D(i, f"$7 burger and fries at {n}", scope="brand", brand=n.lower(), days=None, start_time=None,  # noqa: E731
                                 end_time=None, venue_extra={"name": n}, dist=300 + i, **{"tags": {}, "deal_type": "special", **kw})
    r = R.rank_all([D(1, "$5 drafts"), chain(20, "Sonic"), chain(21, "Wendys"), chain(22, "Appco", tags={"gate": ["app"]})], hh)
    assert [int(d["deal_id"], 16) for d in r["deals"]] == [1]
    assert {int(d["deal_id"], 16) for d in r["chain_other"]} == {20, 21}, "never one that needs an app"
    late = [D(30 + i, f"$9 dinner plate number {i}", start_time="19:30", end_time="22:00", tags={"daypart": ["dinner"]}) for i in range(8)]
    n = lambda **kw: len(R.rank_all(late, {"now": now, "intent": {}, **kw})["deals"])  # noqa: E731
    assert n() == n(when_asked=True) == 8, "later today fills the answer, timed ask or not"


def test_an_item_ask_drops_another_days_rows_only_when_it_names_a_time():
    from dealfinder.atlas import intent as I
    now = datetime(2026, 11, 10, 17, 30, tzinfo=NY)
    rows = [D(1, "$5 tacos"), D(2, "$3 tacos", days=[3])]
    ids = lambda r: [int(d["deal_id"], 16) for d in r["deals"]]  # noqa: E731
    asks = {"tacos": False, "tacos tonight": True, "tacos open now": True, "tacos tuesday 6pm": True}
    for q, timed in asks.items():
        r = R.rank_find(rows, {"now": now, "intent": I.parse(q, now)})
        assert ids(r) == ([1] if timed else [1, 2]) and len(r["other_day"]) == int(timed), (q, ids(r))
    assert ids(R.rank_find(rows, {"now": now, "intent": I.parse("tacos", now), "when_asked": True})) == [1]


def test_another_days_rows_leave_the_page_to_what_is_on_and_to_the_chain_fill():
    """(2026-12-22) Tuesday 17:30, a sparse area: a happy hour on now, one over at 5pm, six on other days, chains on.
    Only 3 of 10 rows of such a Salt Lake City answer were on, and the other seven, being local rows, kept the chain
    fill out. Now: what is on, then what starts later, then labelled chain rows; the rest is returned apart."""
    now = datetime(2026, 11, 10, 17, 30, tzinfo=NY)
    hh = {"now": now, "intent": {"dayparts": ["happy_hour"], "daypart_source": "text"}, "local_supply": 9}
    rows = [D(1, "$5 drafts and $6 wings"), D(2, "$4 wells and $5 sliders", start_time="15:00", end_time="17:00"),
            D(3, "Late happy hour: $4 drafts and $6 nachos", start_time="21:00", end_time="23:00")]
    rows += [D(10 + i, f"$5 tacos number {i}", days=[3]) for i in range(6)]
    rows += [D(20, "$4 drafts and $5 fries", days=None, start_time="14:00", end_time="16:00")]     # days unlisted, over
    r = R.rank_all(rows, hh)
    assert [int(d["deal_id"], 16) for d in r["deals"]] == [1, 3], [(d["deal_id"][-2:], d["rank_tier"]) for d in r["deals"]]
    assert {int(d["deal_id"], 16) for d in r["other_day"]} == {2, 20, *range(10, 16)}
    assert {k for d in r["other_day"] for k in d if k[0] == "_"} <= {k for d in r["deals"] for k in d if k[0] == "_"}
    # nothing on or coming that day: they are what is coming up, as before
    r = R.rank_all(rows[3:9], hh)
    assert len(r["deals"]) == 6 and r["other_day"] == []


def test_round7_find_groups_order_and_labels():
    now = datetime(2026, 11, 10, 12, 30, tzinfo=NY)
    taq = {"cuisine": "mexican", "name": "Taqueria Uno"}
    rows = [
        D(1, "$8 burrito lunch special", start_time="11:00", end_time="15:00", dist=600),               # on now
        D(2, "Chipotle: $6 burrito bowl Tuesday", scope="brand", brand="chipotle", dist=300, start_time="11:00",
          end_time="15:00", venue_extra={"name": "Chipotle", "cuisine": "mexican"}),                     # chain, on now
        D(3, "Burrito night: $9 burritos", start_time="17:00", end_time="21:00", dist=200),             # later today
        D(4, "Taco Tuesday: $3 tacos", start_time="11:00", end_time="22:00", dist=250, venue_extra=taq),  # venue match
        D(5, "$10 margaritas", start_time="11:00", end_time="22:00", dist=150, venue_extra={**taq, "name": "Cantina"}),
        D(6, "Free burrito for new rewards members", tags={"gate": ["new_customer", "app"]}, start_time=None,
          end_time=None, dist=100),                                                                      # sign-up
        D(7, "$2 off burritos in the app", tags={"gate": ["app"]}, start_time="11:00", end_time="15:00", dist=120),
        D(8, "Burrito Monday: $7 burritos", days=[0], start_time="11:00", end_time="22:00", dist=100),  # another day
        D(9, "$5 burrito value menu", tags={"basis": ["standing_value_menu"]}, start_time=None, end_time=None, dist=400),
    ]
    res = _find(rows, "burritos near me", now)
    got = [(d["deal_id"][-1], d["group"]) for d in res["deals"]]
    groups = [d["group"] for d in res["deals"] if not d.get("needs")]
    assert groups == sorted(groups, key=R.FIND_GROUPS.index), got                 # groups in their order
    # (owner, 2026-11-19) the app answer follows the walk-in ones that are on then or later today
    assert [i for i, _ in got].index("7") > max([i for i, _ in got].index(k) for k in ("1", "2", "3", "9")), got
    # (owner, 2026-11-19) an app offer anyone with the app gets is an answer, labelled ("app deals are fine as long as
    # you note that"); a sign-up reward stays gated, last
    assert {i for i, g in got if g == "match_now"} == {"1", "2", "7"}, got        # the chain's burrito deal is a row
    assert dict(got)["3"] == "match_later" and dict(got)["4"] == "venue_match" and dict(got)["8"] == "another_day", got
    assert dict(got)["9"] == "everyday" and dict(got)["6"] == "gated", got
    assert "5" not in dict(got), "a margarita list at a taqueria is not a burrito answer"
    gated = [d for d in res["deals"] if d["group"] == "gated"]
    assert gated[-1]["deal_id"].endswith("6") and gated[-1]["label"] == "new members only", "sign-ups last in their group"
    lab = {d["deal_id"][-1]: d["label"] for d in res["deals"]}
    assert lab["1"] == "on now" and lab["4"] == "at a burrito place" and lab["7"] == "on now; needs the app", lab
    assert next(d for d in res["deals"] if d["deal_id"].endswith("7"))["needs"] == "the app"
    # (review of #34) a walk-in deal on now in the far ring is a walk-in answer too: the app offer follows it
    far = [D(1, "$8 burrito lunch special", start_time="11:00", end_time="15:00", dist=2000), rows[6]]
    assert [d["deal_id"][-1] for d in _find(far, "burritos near me", now)["deals"]] == ["1", "7"]
    both = [D(7, "Free burrito with a $1+ purchase in the app", tags={"gate": ["app", "loyalty"]}, start_time="11:00",
              end_time="15:00", dist=120)]
    assert _find(both, "burritos near me", now)["deals"][0]["needs"] == "the app and a rewards account"
    assert lab["9"] == "everyday price: $5 burrito", lab["9"]                     # round 8: the price in the label
    assert res["chains"] == [] and res["group_totals"]["match_now"] == 3
    # nothing depends on limit: the first page is a prefix; a channel ask lifts the app offer into the matches
    res2 = _find(rows, "order burritos in the app", now)
    assert any(d["deal_id"].endswith("7") and d["group"] == "match_now" for d in res2["deals"]), \
        [(d["deal_id"], d["group"]) for d in res2["deals"]]


def test_round7_meal_asks_food_first_on_before_later():
    now = datetime(2026, 11, 14, 11, 0, tzinfo=NY)                    # Saturday 11am
    bar = {"amenity": "bar"}
    rows = [
        D(1, "Bottomless brunch $35", start_time="12:00", end_time="16:00", dist=100),                # starts in an hour
        D(2, "Weekend brunch: $16 eggs benedict and coffee", start_time="10:00", end_time="15:00", dist=700),   # on
        D(3, "$5 beers, $6 wine, $8 cocktails", start_time="11:00", end_time="15:00", dist=50, venue_extra=bar,
          tags={"daypart": ["brunch", "lunch"]}),
    ]
    res = _find(rows, "brunch", now)
    ids = [d["deal_id"][-1] for d in res["deals"]]
    assert ids[0] == "2", ("a brunch deal that is on outranks one that starts later", ids)
    lunch_now = datetime(2026, 11, 10, 12, 30, tzinfo=NY)
    rows = [
        D(4, "$6 drafts, $8 well drinks, $9 wine, $4 fries", start_time="11:00", end_time="19:00", dist=50, venue_extra=bar),
        D(5, "$12 lunch special: sandwich and soup", start_time="11:00", end_time="15:00", dist=900),
    ]
    res = _find(rows, "cheap lunch under $15", lunch_now)
    assert [d["deal_id"][-1] for d in res["deals"]] == ["5"], "a bar's drink list never leads (or pads) a lunch ask"


def test_round7_channel_and_deal_type_asks():
    now = datetime(2026, 11, 10, 12, 30, tzinfo=NY)
    rows = [
        D(1, "$5 off delivery orders over $25", start_time="11:00", end_time="22:00", dist=500, channel="delivery"),
        D(2, "$9 lunch special", start_time="11:00", end_time="15:00", dist=100),
        D(3, "BOGO tacos Tuesday", start_time="11:00", end_time="22:00", dist=300, days=[1]),
    ]
    res = _find(rows, "delivery deal", now)
    groups = {d["deal_id"][-1]: d["group"] for d in res["deals"]}
    assert groups["1"] == "match_now" and groups["2"] == "walk_in", groups
    res = _find(rows, "BOGO", now)
    assert [d["deal_id"][-1] for d in res["deals"]] == ["3"]


def test_round8_time_limited_specials_are_matches_and_everyday_has_no_window():
    """Round 8, fault 2: Taco Tuesday combos, weekday lunch specials and a $1 lunch combo Mon-Fri were filed under
    `everyday`. A stated window (or a discount basis) makes a row a match; only a standing price is everyday."""
    now = datetime(2026, 11, 10, 12, 30, tzinfo=NY)                        # Tuesday 12:30
    rows = [
        D(1, "$1 lunch combo: any burger plus a side and fountain drink, dine-in Mon-Fri", days=[0, 1, 2, 3, 4],
          start_time=None, end_time="15:00", tags={"basis": ["lunch_special", "special_price", "bundle_price"]}, dist=300),
        D(2, "Taco Tuesday combo: 3 tacos and a soda $10", days=[1], start_time=None, end_time=None,
          tags={"basis": ["combo", "bundle_price"]}, dist=200),
        D(3, "$3.50 taco", start_time=None, end_time=None, tags={"basis": ["everyday_value", "days_unstated",
                                                                           "hours_unstated"], "item": ["taco"]},
          dist=150, venue_extra={"opening_hours": "Mo-Su 10:00-22:00"}),
        D(4, "Value menu: $2 tacos, $3 burritos", start_time=None, end_time=None,
          tags={"basis": ["standing_value_menu", "time_limited"]}, dist=500),
    ]
    g = {d["deal_id"][-1]: d["group"] for d in _find(rows, "burger", now)["deals"]}
    assert g.get("1") == "match_now", g
    res = _find(rows, "tacos", now)
    g = {d["deal_id"][-1]: d for d in res["deals"]}
    assert g["2"]["group"] == "match_now", "a Taco Tuesday combo is time-limited, never everyday"
    # an everyday price holds whenever the place is open: "days not listed" does not apply to a menu price
    assert g["3"]["group"] == "everyday" and g["3"]["at_status"] == "on_now", g["3"]["when"]
    assert g["3"]["label"] == "everyday price: $3.50 taco", g["3"]["label"]
    assert g["4"]["group"] == "everyday", "a value menu with no window stays everyday whatever other basis it carries"
    # everyday rows: by distance band, then price
    labels = [d["label"] for d in res["deals"] if d["group"] == "everyday"]
    assert labels[0].startswith("everyday price: $3.50"), labels
    assert R.everyday_of(rows[0], R.profile(rows[0])) is False and R.everyday_of(rows[3], R.profile(rows[3])) is True


def test_round8_precision_head_item_terms_slice_cheap_free_channel():
    """Round 8, fault 4: the 24 bad rows of the independent hand-check, as rules."""
    now = datetime(2026, 11, 10, 12, 30, tzinfo=NY)
    on = {"start_time": "11:00", "end_time": "16:00"}
    rows = [
        D(1, "$17.25 sashimi lunch special: 9 pieces assorted raw fish, with miso soup and salad", **on),
        D(2, "Weekday pre-fixe lunch box with soup or salad, main, dessert", **on,
          items=[{"name": "lunch box", "price": 21}]),
        D(3, "$14 kale salad and soup lunch", **on),
        D(4, "$23 surf & turf", **on, items=[{"name": "surf & turf (surfside & a cheeseburger)", "price": 23}]),
        D(5, "Weekday happy hours Mon-Thu 3-7pm", **on, items=[{"name": "drinks, appetizers and burgers at special prices"}]),
        D(6, "$9 smash burger and fries", **on),
        D(7, "Lunch special", **on),
        D(8, "Carryout: large 1-topping pizza from $8.99", **on),
        D(9, "$1.50 cheese slice", **on),
        D(10, "Adult happy meal $28: smashburger, fries, draft cocktail", **on),
        D(11, "Gluten-free pie lunch special for $15.95", **on, tags={"basis": ["free_with_purchase", "lunch_special"]}),
        D(12, "Free garlic knots with any pie", **on),
        D(13, "$8 Quarter Pounder meal", **on, summary="Excluded from delivery orders."),
        D(14, "99-cent any-size soft drink with purchase", **on, channel="app",
          items=[{"name": "any-size soft drink", "price": 0.99}]),
        D(15, "$5 off delivery orders over $25", **on, channel="delivery"),
        D(16, "$6 meal: bacon, egg & cheese sandwich, hash browns and medium coffee", **on,
          items=[{"name": "bacon, egg & cheese sandwich", "price": None}, {"name": "medium coffee", "price": None}]),
    ]
    ids = lambda q: {d["deal_id"][-2:].lstrip("0") if False else int(d["deal_id"], 16): d["group"]  # noqa: E731
                     for d in _find(rows, q, now)["deals"]}
    salad = ids("salad")
    assert 3 in salad and not {1, 2} & set(salad), ("a side salad is not a salad deal", salad)
    burger = ids("burger")
    assert 6 in burger and not {4, 5} & set(burger), ("inside another dish / a price-less list is not a burger deal", burger)
    assert 7 not in ids("lunch"), "no terms: never a match"
    sl = ids("slice of pizza")
    assert sl.get(9) == "match_now" and sl.get(8) != "match_now", ("a whole pie is not a slice", sl)
    assert ids("pizza").get(8) == "match_now", "... but it is pizza"
    cheap = ids("cheap eats")
    assert 10 not in cheap and 9 in cheap, ("a $28 'happy meal' is not cheap eats", cheap)
    free = ids("free")
    assert 12 in free and 11 not in free, ("gluten-free is not free", free)
    dl = ids("delivery deal")
    assert dl.get(15) == "match_now" and dl.get(13) != "match_now", ("'excluded from delivery' is not a delivery deal", dl)
    assert 14 not in ids("pickup deal"), "a 99-cent soda is not a pickup deal"
    assert 16 not in ids("coffee") and 16 in ids("sandwich"), "the later parts of a meal are its sides"
    assert R.head_hit(__import__("dealfinder.atlas.intent", fromlist=["x"]).pattern_for("burrito"),
                      "Lunch special: 2 crunchy tacos + soda or 1 handheld burrito + soda") is True


def test_chain_offers_are_filler_in_find_mode():
    """2026-11-18 random-city rolls: national chain offers led 4 in 5 meal answers in thin places and the same
    McDonald's / Taco Bell rows came back in most of one caller's seven asks. Inside a group a local offer comes
    first, then a chain offer its own page confirms, then a third-party report; at most CHAIN_ROWS_MAX chain offers
    on the first page; a chain or everyday row this client saw today is not repeated unless nothing else is left."""
    from dealfinder.atlas import intent as I
    now = datetime(2026, 11, 10, 12, 30, tzinfo=NY)
    on = {"start_time": "11:00", "end_time": "16:00"}

    def chain(i, name, dist, **kw):
        return D(i, f"$6 lunch combo at {name}", scope="brand", brand=name.lower(), dist=dist, **on,
                 venue_extra={"name": name}, **kw)
    rows = [chain(1, "Wendys", 100), chain(2, "Sonic", 200, trust="reported", tags={"origin": ["third_party"]}),
            chain(3, "Arbys", 300), chain(4, "Zaxbys", 400),
            D(5, "$9 lunch special: sandwich and soup", dist=900, **on)]
    res = R.rank_find(rows, {"now": now, "intent": I.parse("lunch", now)})
    got = [int(d["deal_id"], 16) for d in res["deals"]]
    assert got[0] == 5, ("the local lunch special leads, nearer chain combos follow", got)
    assert sum(1 for d in res["deals"] if d["chain"]) == R.CHAIN_ROWS_MAX and 2 not in got, got
    # the next ask by the same caller: a chain promotion on now that it saw comes after the new rows, marked shown
    # before (review of #23: hiding it left real, on-time offers out of the answer), still within CHAIN_ROWS_MAX
    seen = {f"{i:016x}": {"n": 1, "last_shown": now.isoformat()} for i in got}
    res2 = R.rank_find(rows, {"now": now, "intent": I.parse("lunch", now), "seen": seen})
    got2 = [int(d["deal_id"], 16) for d in res2["deals"]]
    assert got2[:2] == [5, 4] and sum(1 for d in res2["deals"] if d["chain"]) == R.CHAIN_ROWS_MAX, (got, got2)
    assert all(d["shown_before"] for d in res2["deals"] if int(d["deal_id"], 16) in got and d["chain"]), res2["deals"]
    # a seen chain EVERYDAY price is filler: hidden unless nothing else is left (then one, marked shown before)
    ev = [D(i, f"Value menu from $1.99 at {n}", scope="brand", brand=n.lower(), dist=100 * i, venue_extra={"name": n},
            tags={"basis": ["standing_value_menu"], "category": ["food"]}, start_time=None, end_time=None)
          for i, n in ((6, "Wendys"), (7, "Arbys"))]
    seen_ev = {f"{i:016x}": {"n": 1, "last_shown": now.isoformat()} for i in (6, 7)}
    res3 = R.rank_find(ev, {"now": now, "intent": I.parse("lunch", now), "seen": seen_ev})
    assert len(res3["deals"]) == 1 and res3["deals"][0]["shown_before"], res3["deals"]
    # a chain offer ON the asked item is the answer, not filler: no cap, not hidden as seen
    burgers = [D(10 + i, f"$8 burger meal at {n}", scope="brand", brand=n.lower(), dist=150 * (i + 1), **on,
                 venue_extra={"name": n}, tags={"item": ["burger"]}) for i, n in enumerate(("Wendys", "Sonic", "Arbys"))]
    seen_b = {f"{10:016x}": {"n": 1, "last_shown": now.isoformat()}}
    res4 = R.rank_find(burgers, {"now": now, "intent": I.parse("cheap burgers", now), "seen": seen_b})
    assert len(res4["deals"]) == 3, [d["title"] for d in res4["deals"]]


def test_chain_filler_gives_way():
    """2026-11-18 chain precision: McDonald's $8 Quarter Pounder meal, reported only by news, led five "burgers"
    answers: a chain promo only third parties report follows every other row. A national order-wide discount follows
    the chain offers of its own group; (review of #27) it is not moved behind farther or other-group rows (moved
    behind a farther local row it also fell behind everyday prices and other days' rows)."""
    from dealfinder.atlas import intent as I
    now = datetime(2026, 11, 10, 12, 30, tzinfo=NY)
    on = {"start_time": "11:00", "end_time": "16:00"}
    pj = D(1, "20% off regular menu-price items at participating locations", scope="brand", brand="papa johns", dist=200,
           **on, venue_extra={"name": "Papa John's"})
    assert R.order_wide(pj) and not R.order_wide(D(9, "$7.99 Dave's Single combo", scope="brand", brand="wendys"))
    assert not R.order_wide(D(8, "20% off all drinks", dist=100)), "a place's own discount is not chain filler"
    rows = [pj, D(2, "$6 lunch combo", scope="brand", brand="sonic", dist=300, **on, venue_extra={"name": "Sonic"}),
            D(3, "$9 lunch special: sandwich and soup", dist=1800, **on)]
    res = R.rank_find(rows, {"now": now, "intent": I.parse("lunch", now), "near_m": 1200})
    got = [int(d["deal_id"], 16) for d in res["deals"]]
    assert got == [3, 2, 1], ("the farther local special (2026-12-26), then the chain combo, then the order-wide discount", got)
    # no local offer on at the time: the discount keeps its place
    res = R.rank_find(rows[:2], {"now": now, "intent": I.parse("lunch", now), "near_m": 1200})
    assert [int(d["deal_id"], 16) for d in res["deals"]] == [2, 1]
    # a chain promo only news reports never leads, even on the asked item
    qp = D(4, "$8 Quarter Pounder with Cheese meal", scope="brand", brand="mcdonalds", dist=100, **on, trust="corroborated",
           venue_extra={"name": "McDonald's"}, tags={"item": ["burger"]},
           evidence=[{"url": "https://news.example/mcd", "kind": "editorial", "page_confirmed": 1}])
    local = D(5, "$12 burger and fries", dist=600, start_time=None, end_time=None, tags={"basis": ["everyday_value"],
              "item": ["burger"]}, venue_extra={"opening_hours": "Mo-Su 10:00-22:00"})
    res = R.rank_find([qp, local], {"now": now, "intent": I.parse("cheap burgers", now), "near_m": 1200})
    got = [int(d["deal_id"], 16) for d in res["deals"]]
    assert got == [5, 4] and "reported by another site" in res["deals"][1]["label"], (got, res["deals"])


def test_round8_near_first_then_farther_and_one_row_per_chain():
    """Round 8, faults 1 and 3: everything within near_m first (every group), rows beyond it a trailing `farther`
    group only to reach 15; the lead is the nearest usable row (certain before hedged in its band); a chain once."""
    now = datetime(2026, 11, 10, 12, 30, tzinfo=NY)
    on = {"start_time": "11:00", "end_time": "16:00"}
    rows = [
        D(1, "$5 burrito special", **on, dist=1800),                                   # on now, far
        D(2, "$7 burrito bowl lunch", **on, dist=900),                                 # on now, near
        D(3, "$9 burrito", start_time=None, end_time=None, tags={"basis": ["everyday_value"]}, dist=300,
          venue_extra={"opening_hours": "Mo-Su 10:00-22:00"}),                        # everyday, near
        D(4, "Burrito night: $8 burritos", start_time="17:00", end_time="21:00", dist=1500),   # later, far
        D(5, "$6 burrito Tuesday", start_time=None, end_time=None, days=[1], dist=100,
          tags={"basis": ["hours_unstated"]}),                                         # likely on, nearest
        D(6, "$6 Chipotle burrito Tuesday", scope="brand", brand="chipotle", dist=400, **on,
          venue_extra={"name": "Chipotle", "cuisine": "mexican"}),
        D(7, "Chipotle value menu: $8 entrees", scope="brand", brand="chipotle", dist=400, start_time=None, end_time=None,
          items=[{"name": "burrito", "price": 8}, {"name": "bowl", "price": 8}],
          tags={"basis": ["standing_value_menu"]}, venue_extra={"name": "Chipotle", "cuisine": "mexican"}),
    ]
    from dealfinder.atlas import intent as I
    res = R.rank_find(rows, {"now": now, "intent": I.parse("burrito", now), "near_m": 1200})
    got = [(int(d["deal_id"], 16), d["group"]) for d in res["deals"]]
    groups = [g for _, g in got]
    assert [i for i, _ in got] == [5, 2, 1, 6, 3, 4], ("(2026-12-26) the far local row on now above the chain's", got)
    assert [i for i, g in got if g == "farther"] == [1, 4], ("far rows trail, on-now first", got)
    assert all(d["venue"]["distance_m"] <= 1200 for d in res["deals"] if d["group"] != "farther")
    assert got[0][0] == 5, ("the nearest on-now row leads; a certain one 900 m away is in a farther band", got)
    assert sum(1 for i, _ in got if i in (6, 7)) == 1, ("one row per chain", got)
    both = [r for r in rows if int(r["deal_id"], 16) != 7] + [D(8, "Chipotle: $8 burrito value meal", scope="brand",
            brand="chipotle", dist=400, start_time=None, end_time=None, tags={"basis": ["standing_value_menu"]},
            venue_extra={"name": "Chipotle", "cuisine": "mexican"})]
    res2 = R.rank_find(both, {"now": now, "intent": I.parse("burrito", now), "near_m": 1200})
    got2 = [int(d["deal_id"], 16) for d in res2["deals"]]
    assert (6 in got2) != (8 in got2), ("THE chain rule (2026-11-19): one row per chain, even two deals ON the item", got2)
    later = R.rank_find(both, {"now": now, "intent": I.parse("burrito", now), "near_m": 1200, "paging": True})
    assert {6, 8} <= {int(d["deal_id"], 16) for d in later["deals"]}, "the chain's other deal is on the later pages"
    lab = {i: d["label"] for (i, _), d in zip(got, res["deals"])}
    assert lab[1].startswith("farther, 1.8 km; on now"), lab[1]
    # no near_m (a hand-built ctx): no farther group, as before
    assert "farther" not in {d["group"] for d in _find(rows, "burrito", now)["deals"]}


# ------------------------------------------------------------------ round 9

_EVERY = {"start_time": None, "end_time": None}
_OPEN = {"opening_hours": "Mo-Su 07:00-23:00"}


def _menu(i, title, basis="everyday_value", item=None, price=None, dist=300, **kw):
    tags = {"basis": [basis, "days_unstated", "hours_unstated"], **({"item": [item]} if item else {})}
    name = title.split(" ", 1)[-1]
    summ = f"{name}: on the menu, its everyday price."
    m = re.match(r"\$(\d+(?:\.\d\d)?) ", title)
    kw.setdefault("items", [{"name": name.lower(), "price": float(m.group(1)) if m else price}])
    return D(i, title, dist=dist, tags=tags, venue_extra=kw.pop("venue_extra", _OPEN), summary=summ, price=price,
             **_EVERY, **kw)


def test_menu_prices_follow_every_real_offer_of_an_item_ask():
    """(2026-12-04, board #72; the owner wants real advertised offers first) In an item ask a plain menu price
    ("$18 chargrilled burger") ranks after every offer on the item: the ones on now, later, farther than near_m,
    on another day and behind a condition. Before, group menu_price sat fourth and a menu price 150 m away came
    above a real offer 1.4 km away or on another day. Menu prices stay in the answer, labelled as menu prices."""
    from dealfinder.atlas import intent as I
    now = datetime(2026, 11, 10, 12, 30, tzinfo=NY)           # a Tuesday
    rows = [_menu(1, "$18 Chargrilled burger", basis="menu_price", item="burger", price=18, dist=150),
            _menu(2, "$32 Dry-aged beef burger", basis="menu_price", item="burger", price=32, dist=1400),   # beyond near_m
            D(3, "Lunch special: $9 burger and fries", start_time="11:00", end_time="15:00", dist=1500),     # on now, far
            D(4, "Burger night: $8 burgers", days=[3], start_time="17:00", end_time="21:00", dist=300),      # Thursday
            D(5, "$10 burger and a beer", start_time="16:00", end_time="19:00", dist=400),                   # later today
            D(6, "$7 smash burger, weekdays 11-3", start_time="11:00", end_time="15:00", dist=250)]          # on now
    res = R.rank_find(rows, {"now": now, "intent": I.parse("burger", now), "near_m": 1200})
    got = [(int(d["deal_id"], 16), d["group"]) for d in res["deals"]]
    order = [i for i, _ in got]
    assert set(order) == {1, 2, 3, 4, 5, 6}, got
    assert order[-2:] == [1, 2], ("both menu prices last, the near one first", got)
    assert dict(got) == {6: "match_now", 5: "match_later", 3: "farther", 4: "another_day",
                                                1: "menu_price", 2: "farther"}, got
    assert order[:4] == [6, 5, 3, 4], got
    labels = {int(d["deal_id"], 16): d["label"] for d in res["deals"]}
    assert labels[1] == "menu price: $18 burger" and labels[2].startswith("farther, 1.4 km; menu price: $32"), labels
    # with no offer at all the menu prices are still the answer's rows (nothing is dropped by the reorder)
    only = R.rank_find(rows[:2], {"now": now, "intent": I.parse("burger", now), "near_m": 1200})
    assert [int(d["deal_id"], 16) for d in only["deals"]] == [1, 2]
    # the next page (every row, in order) ends with them too
    near = [D(10 + i, f"$7 smash burger special {i}", start_time="11:00", end_time="15:00", dist=200 + 20 * i) for i in range(5)]
    far = [D(30 + i, f"Lunch: $9 burger and fries {i}", start_time="11:00", end_time="15:00", dist=1300 + 20 * i) for i in range(12)]
    paged = R.rank_find(rows[:2] + near + far, {"now": now, "intent": I.parse("burger", now), "near_m": 1200, "paging": True,
                                                 "exclude": [f"{99:016x}"]})["deals"]
    assert [int(d["deal_id"], 16) for d in paged][-2:] == [1, 2], [int(d["deal_id"], 16) for d in paged]


def test_item_asks_are_ordered_by_relation_inside_a_group():
    """(2026-12-04, owner decision 2; board #162) "cheeseburger": the cheeseburger rows of a group come before its
    plain-burger rows (match relation broader), whatever is nearer; a row on another day still follows what is on."""
    from dealfinder.atlas import intent as I
    now = datetime(2026, 11, 10, 12, 30, tzinfo=NY)           # a Tuesday
    lunch = {"start_time": "11:00", "end_time": "15:00"}
    rows = [D(1, "$9 burger and fries", dist=100, **lunch), D(2, "$11 smash burger lunch", dist=150, **lunch),
            # (a chain's row: under the old keys a chain row followed every local row of its group, whatever it was)
            D(3, "$12 cheeseburger and fries", dist=390, brand="wendys", venue_extra={"name": "Wendy's"}, **lunch),
            D(4, "Lunch: $10 double cheeseburger", dist=380, **lunch),
            D(5, "Thursday: $8 cheeseburgers", days=[3], dist=120, **lunch), D(6, "Thursday: $7 burgers", days=[3], dist=90, **lunch)]
    # (row 4 was shown to this client an hour ago: under the old keys a shown row followed every new row of its
    # group, so the plain burgers led the cheeseburgers; the relation now decides before that)
    res = R.rank_find(rows, {"now": now, "intent": I.parse("cheeseburger", now), "near_m": 1200,
                             "seen": {f"{i:016x}": {"n": 1, "last_shown": (now - timedelta(hours=1)).isoformat()} for i in (3, 4)}})
    got = [(int(d["deal_id"], 16), d["group"], d["match_rel"]["distance"]) for d in res["deals"]]
    assert sorted(i for i, _, _ in got[:2]) == [3, 4] and [i for i, _, _ in got[2:]] == [1, 2, 5, 6], got
    assert [g for _, g, _ in got] == ["match_now"] * 4 + ["another_day"] * 2 and [k for _, _, k in got] == [0, 0, -1, -1, 0, -1], got
    # an ask for the plain dish has nothing broader to order: nearest first, as before
    plain = R.rank_find(rows, {"now": now, "intent": I.parse("burger", now), "near_m": 1200})
    assert [int(d["deal_id"], 16) for d in plain["deals"]][:2] == [1, 2], [int(d["deal_id"], 16) for d in plain["deals"]]


def test_round9_groups_fill_the_page_and_menu_prices_follow_deals():
    """Round 9, faults 1 and 2: `everyday` no longer stops at 6 while the page has room; menu prices (basis
    menu_price) are their own group after match_later, labelled "menu price: $13 burrito", by band then price, never
    in a best-mode answer."""
    now = datetime(2026, 11, 10, 12, 30, tzinfo=NY)
    rows = [_menu(i, f"${8 + i % 3} burrito", item="burrito", dist=100 + 30 * i) for i in range(1, 11)]   # 10 everyday
    rows += [D(20, "Burrito night: $9 burritos", start_time="17:00", end_time="21:00", dist=200)]          # later today
    rows += [_menu(30, "$14 Carne asada burrito", basis="menu_price", item="burrito", price=14, dist=150),
             _menu(31, "$13 Chicken burrito", basis="menu_price", item="burrito", price=13, dist=250),
             _menu(32, "$12 Veggie burrito", basis="menu_price", item="burrito", price=12, dist=900),
             _menu(33, "$16 Burger deluxe", basis="menu_price", item="burger", price=16, dist=120,
                   venue_extra={**_OPEN, "cuisine": "mexican"}),
             # ingest may re-class an everyday row to menu_price and leave both tags: menu_price wins
             D(34, "$15 Steak burrito", dist=180, price=15, venue_extra=_OPEN, **_EVERY,
               tags={"basis": ["everyday_value", "menu_price"], "item": ["burrito"]})]
    from dealfinder.atlas import intent as I
    res = R.rank_find(rows, {"now": now, "intent": I.parse("burrito", now), "near_m": 1200})
    got = [(int(d["deal_id"], 16), d["group"]) for d in res["deals"]]
    groups = [g for _, g in got]
    assert groups == sorted(groups, key=R.FIND_GROUPS.index), got
    assert groups.count("everyday") == 10, ("no cap of 6 while the page has room", got)
    # (2026-12-04, board #72) a menu price is no offer: its group is the last one, after every offer's
    assert R.FIND_GROUPS[-1] == "menu_price" and R.FIND_GROUPS.index("match_later") < R.FIND_GROUPS.index("menu_price")
    menu = [(i, d["label"]) for (i, g), d in zip(got, res["deals"]) if g == "menu_price"]
    assert [i for i, _ in menu] == [31, 30, 34, 32], ("400 m band, then price; menu_price wins over everyday_value", menu)
    assert dict(menu)[31] == "menu price: $13 burrito" and 33 not in dict(menu), menu
    assert 33 not in {i for i, _ in got}, "a menu price of another dish is no answer, not even a venue match"
    # the page limit still holds: with 15 rows of deals and everyday prices, the 6-cap applies again to make room
    many = rows + [_menu(40 + i, f"$9 bean burrito {i}", item="burrito", dist=150 + i) for i in range(10)]
    res = R.rank_find(many, {"now": now, "intent": I.parse("burrito", now), "near_m": 1200})
    first = [d["group"] for d in res["deals"][:R.FIND_LIMIT]]
    assert first.count("everyday") >= 6 and "match_later" in first, first
    # a meal ask, "cheap" and best mode never serve menu prices
    assert not [d for d in _find(rows, "lunch", now)["deals"] if "menu_price" in R._basis(d)]
    assert not [d for d in _find(rows, "cheap burrito", now)["deals"] if "menu_price" in R._basis(d)]
    best = R.rank_all(rows, {"now": now, "intent": {}})
    assert not [d for d in best["deals"] + best["also"] if "menu_price" in R._basis(d)]


def test_round9_everyday_summary_is_not_a_schedule_in_best_mode():
    """Round 9, fault 6: "its everyday price" in a menu line's summary was read as "every day", so best-mode answers
    (no words, late night food) served menu prices as all-day deals. They are standing rows: after real deals."""
    now = datetime(2026, 11, 10, 12, 30, tzinfo=NY)
    menu = _menu(1, "$7.50 Classic fried chicken sandwich", item="chicken sandwich", dist=100)
    real = D(2, "$6 drafts and $5 wings", start_time="11:00", end_time="19:00", dist=600)
    assert R.with_text_schedule(menu) is menu
    out = R.rank_all([menu, real], {"now": now, "intent": {}})
    tiers = {int(d["deal_id"], 16): d["rank_tier"] for d in out["deals"]}
    assert tiers[2] < R.TIER_STANDING and tiers.get(1, R.TIER_STANDING) == R.TIER_STANDING, tiers
    assert [int(d["deal_id"], 16) for d in out["deals"]][0] == 2


def test_round9_head_noun_addons_and_meal_fit():
    """Round 9, fault 3: the hand-check's wrong-item rows, as rules."""
    now = datetime(2026, 11, 10, 12, 30, tzinfo=NY)
    tacos = _menu(1, "$12 3 Pollo asado tacos", item="taco", items=[
        {"name": "3 pollo asado tacos", "price": 12}, {"name": "pollo asado burrito", "price": 12}])
    combo = D(2, "Poke bowl or sushi burrito with a drink & chip for $3 more", start_time=None, end_time=None,
              tags={"basis": ["bundle_price", "days_unstated", "hours_unstated"], "item": ["burrito"]},
              items=[{"name": "drink & chip add-on to poke bowl or sushi burrito", "price": 3}], venue_extra=_OPEN)
    real = _menu(3, "$10 Pollo asado burrito", item="burrito")
    ids = {int(d["deal_id"], 16) for d in _find([tacos, combo, real], "burritos near me", now)["deals"]}
    assert ids == {3}, ids
    salad = _menu(4, "$9.95 La Pizza house salad", item="pizza")
    pie = _menu(5, "$3 Cheese pizza slice", item="pizza")
    ids = {int(d["deal_id"], 16) for d in _find([salad, pie], "pizza", now)["deals"]}
    assert ids == {5}, ("a house salad is not a pizza", ids)
    bowl = _menu(6, "$13 Create your own rice bowl", item="salad")
    assert not _find([bowl], "salad", now)["deals"], "an item tag alone never makes a rice bowl a salad"
    thai = _menu(7, "$5 Thai iced tea (bubble tea)", item="boba")
    noboba = _menu(8, "$5 Thai iced tea (no boba)", item="boba")
    taro = _menu(9, "$6 Taro milk tea", item="boba")
    bb = _menu(10, "$13 BB (crispy chicken sandwich)", item="chicken sandwich")
    assert {int(d["deal_id"], 16) for d in _find([thai, noboba, taro], "bubble tea", now)["deals"]} == {9}
    assert [int(d["deal_id"], 16) for d in _find([bb], "chicken sandwich", now)["deals"]] == [10]
    rice = D(11, "Weekday lunch 12-4:30pm: entrées come with 1 free white rice", start_time="12:00", end_time="16:30",
             tags={"basis": ["free_with_purchase", "time_limited"], "daypart": ["lunch"]})
    assert not _find([rice], "cheap eats", now)["deals"]
    # a meal ask: an everyday price is food, and for breakfast breakfast food (not a cookie, not oysters and prosecco)
    morning = datetime(2026, 11, 10, 8, 0, tzinfo=NY)
    cookie = D(12, "$3.95 Cookie", tags={"basis": ["everyday_value", "days_unstated", "hours_unstated"],
                             "daypart": ["breakfast"], "category": ["dessert"]}, venue_extra=_OPEN, **_EVERY)
    bec = D(13, "$6 Egg & cheese on a roll", tags={"basis": ["everyday_value", "days_unstated", "hours_unstated"],
                                                   "daypart": ["breakfast"]}, venue_extra=_OPEN, **_EVERY)
    assert [int(d["deal_id"], 16) for d in _find([cookie, bec], "breakfast", morning)["deals"]] == [13]
    sat = datetime(2026, 11, 14, 12, 30, tzinfo=NY)
    oys = D(14, "Dozen oysters and a bottle of prosecco for $38", venue_extra=_OPEN, **_EVERY,
            tags={"basis": ["bundle_price", "days_unstated", "hours_unstated"], "daypart": ["lunch"]})
    assert not _find([oys], "lunch", sat)["deals"]
    assert R.head_final(__import__("dealfinder.atlas.intent", fromlist=["x"]).pattern_for("bagel"),
                        "Egg & cheese on bagel", "bagel") is True


def test_round9_slice_then_whole_pies_and_filled_bagels():
    """Round 9, fault 4: "slice" serves slice rows (everyday, menu price, specials) first, then whole-pie deals in a
    labelled `whole_pie` group (not dropped); "bagel" takes a bagel with egg & cheese, labelled as such."""
    now = datetime(2026, 11, 10, 12, 30, tzinfo=NY)
    on = {"start_time": "11:00", "end_time": "16:00"}
    rows = [D(1, "Large cheese pizza $12", **on, dist=200), D(2, "$1.50 cheese slice", **on, dist=900),
            _menu(3, "$1.50 Cheese slice", item="pizza", dist=500),
            D(4, "$6 drafts, $7 personal pizzas, $8 cocktails, $9 wine", **on, dist=100)]
    res = _find(rows, "slice of pizza", now)
    got = [(int(d["deal_id"], 16), d["group"], d["label"]) for d in res["deals"]]
    assert [g for _, g, _ in got] == ["match_now", "everyday", "whole_pie"], got
    assert got[2][0] == 1 and got[2][2] == "whole pie; on now", got
    assert 4 not in [i for i, _, _ in got], "a bar list with a personal pizza is not a whole-pie answer"
    bagel = _menu(5, "$7 Turkey ham, egg & cheese bagel", item="bagel")
    plain = _menu(6, "$2 Plain bagel", item="bagel", dist=400)
    lab = {int(d["deal_id"], 16): d["label"] for d in _find([bagel, plain], "bagel", now)["deals"]}
    # round 10: judged against the ask's ceiling: a $7 egg & cheese bagel is over the breakfast-sandwich ceiling ($6)
    assert lab == {5: "menu price: $7 bagel with egg & cheese", 6: "everyday price: $2 bagel"}, lab
    four = _menu(7, "$15 4 De rajas tacos", item="taco")
    assert _find([four], "tacos", now)["deals"][0]["label"] == "everyday price: $15 for 4 tacos"



def test_round10_wrong_items_by_head_noun():
    """Round 10, fault 1: the evaluator's wrong-item rows (nyc_eval/after3), as rules."""
    now = datetime(2026, 11, 10, 12, 30, tzinfo=NY)
    pie = _menu(1, "$8 Banana cream pie slice", basis="menu_price", item="pizza")
    pie["tags"]["family"] = ["slice"]
    real = _menu(2, "$1.50 Cheese slice", item="pizza")
    assert [int(d["deal_id"], 16) for d in _find([pie, real], "slice of pizza", now)["deals"]] == [2]
    assert not _find([pie], "pizza", now)["deals"]
    # coffee: a mixed drink and a tea latte are not coffee; "coffee or tea" still is
    mixed = _menu(3, "$0.50 Coffee, tea & milk - 1 cup", item="coffee")
    tea = _menu(4, "$5.50 Jasmine green milk tea w. latte", basis="menu_price", item="coffee")
    tea2 = _menu(5, "$6 Jasmine milk tea latte", basis="menu_price", item="coffee")
    drip = _menu(6, "$2 Drip coffee", item="coffee")
    ids = {int(d["deal_id"], 16) for d in _find([mixed, tea, tea2, drip], "coffee", now)["deals"]}
    assert ids == {6}, ids
    # burrito: "Pita latifa (falafel burrito)" is a pita
    pita = _menu(7, "$12 Pita latifa (falafel burrito)", basis="menu_price", item="burrito")
    assert not _find([pita], "burrito", now)["deals"]
    # salad: Panera's "half salads" inside a mix & match value menu is no salad price
    pan = D(8, "Mix & Match value menu: 2-10 items at $4.99 each (half sandwiches, half salads, soups)",
            tags={"basis": ["standing_value_menu"]}, venue_extra=_OPEN, **_EVERY)
    res = _find([pan], "salad", now)
    assert not [d for d in res["deals"] if d["group"] in ("everyday", "match_now", "menu_price")], \
        [(d["group"], d["label"]) for d in res["deals"]]
    # dinner: a $7.50 side tossed salad is not a dinner value
    eve = datetime(2026, 11, 10, 19, 0, tzinfo=NY)
    side = _menu(9, "$7.50 Tossed salad", item="salad")
    taco = _menu(10, "$3.50 Carnitas taco", item="taco")
    assert [int(d["deal_id"], 16) for d in _find([side, taco], "dinner", eve)["deals"]] == [10]


def test_round10_ask_ceilings_counts_and_from():
    """Round 10, fault 4: an everyday row above the ASK's ceiling is a menu price for that ask ($9.99 bagel sandwich
    for "bagel", a $5 scoop for "dessert"); a count is said ("$15 for 4 tacos", "(4)", "3 per order"); a floor is
    said as "from"."""
    now = datetime(2026, 11, 10, 12, 30, tzinfo=NY)
    bs = _menu(1, "$9.99 Bay Ridge ham, mustard, cheddar, avocado bagel sandwich", item="sandwich")
    bs["tags"]["family"] = ["sandwich"]
    b = _menu(2, "$2.50 Plain bagel", item="bagel")
    got = {int(d["deal_id"], 16): (d["group"], d["label"]) for d in _find([bs, b], "bagel", now)["deals"]}
    assert got[2] == ("everyday", "everyday price: $2.50 bagel"), got     # (the bagel ceiling is $2.50 now)
    assert got[1][0] == "menu_price" and got[1][1].startswith("menu price: $9.99"), got
    sc = _menu(3, "$5 single scoop of ice cream", item="ice cream")
    sc["tags"]["item"] = ["ice cream", "dessert"]
    got = {int(d["deal_id"], 16): d["group"] for d in _find([sc], "dessert", now)["deals"]}
    assert got == {3: "menu_price"}, got
    assert _find([sc], "ice cream", now)["deals"][0]["group"] == "everyday"    # under the ice-cream ceiling ($6)
    for i, t in ((4, "$15 De rajas tacos (4)"), (5, "$12 Pollo asado tacos (3 per order, soft corn or flour)")):
        lab = _find([_menu(i, t, item="taco")], "tacos", now)["deals"][0]["label"]
        assert re.match(r"everyday price: \$1[25] for [34] tacos$", lab), lab
    assert R.count_of("Daily special: 3 soft tacos for $12") == 3 and R.count_of("Cheese slice") == 1
    fr = _menu(6, "From $23.10 Cheese pizza", basis="menu_price", item="pizza", price=23.10,
               items=[{"name": "cheese pizza", "price": 23.10}])
    fr["tags"]["family"] = ["pizza"]
    lab = _find([fr], "pizza", now)["deals"][0]["label"]
    assert lab == "menu price: from $23.10 pizza", lab


def test_round10_item_ask_also_is_not_padded():
    """Round 10, fault 3: "bubble tea" with no match: `also` never holds bar happy hours."""
    now = datetime(2026, 11, 10, 17, 30, tzinfo=NY)
    hh = D(1, "Happy hour: $5 drafts, $7 cocktails, half off wine", start_time="16:00", end_time="19:00",
           tags={"basis": ["special_price", "time_limited"], "daypart": ["happy_hour"]}, venue_extra=_OPEN)
    res = _find([hh], "bubble tea", now)
    assert not res["deals"] and not res["also"], res["also"]


def test_round10_late_night_food_shows_cheap_food_open_then():
    """Round 10, fault 2: "late night food" (best mode): everyday food prices at places open then follow the real
    deals, labelled; never menu prices; no-words answers keep none."""
    from dealfinder.atlas import intent as I
    fri = datetime(2026, 11, 13, 23, 30, tzinfo=NY)
    late = {"opening_hours": "Mo-Su 10:00-02:00"}
    chain = D(1, "35% off menu-priced orders with Paze", brand="dominos", start_time=None, end_time=None,
              scope="brand", tags={"basis": ["percent_off"]}, venue_extra=late)
    taco = _menu(2, "$4.16 Carnitas taco", item="taco", venue_extra=late)
    taco["tags"].update(family=["taco"], daypart=["lunch", "dinner", "late_night"])
    shut = _menu(3, "$3.50 Taco (1 per order)", item="taco", venue_extra={"opening_hours": "Mo-Su 10:00-21:00"})
    menu = _menu(4, "$18 Torigara ramen", basis="menu_price", item="ramen", venue_extra=late)
    beer = _menu(5, "$5 Bud Light", venue_extra=late)
    addon = _menu(6, "$4.99 fries and soda with a chicken order", venue_extra=late)
    addon["tags"]["daypart"] = ["late_night"]
    res = R.rank_all([chain, taco, shut, menu, beer, addon], {"now": fri, "intent": I.parse("late night food", fri)})
    ids = [int(d["deal_id"], 16) for d in res["deals"]]
    assert 2 in ids and not {3, 4, 5, 6} & set(ids), ids
    row = next(d for d in res["deals"] if int(d["deal_id"], 16) == 2)
    assert row["label"] == "everyday price: $4.16 taco" and row["standing"], row.get("label")
    assert ids.index(2) > 0 or ids == [2]
    res = R.rank_all([taco, menu], {"now": fri, "intent": I.parse("", fri)})
    assert not [d for d in res["deals"] if d.get("label")], "no-words answers carry no everyday rows' labels"


def test_round11_late_night_food_lists_no_other_day_deals():
    """Round 11 (owner's decision): a late-night food answer is the real deals on then / soon, then the cheap food
    open then, then stop. Another day's deals (Taco Tuesday, Saturday's late-night burgers) are not listed, on Fri
    23:30 nor for a client already shown what is on. Other asks keep their other-day rows."""
    from dealfinder.atlas import intent as I
    fri = datetime(2026, 11, 13, 23, 30, tzinfo=NY)
    late = {"opening_hours": "Mo-Su 10:00-02:00"}
    on = D(1, "$2 tacos all night", start_time="22:00", end_time="02:00", tags={"daypart": ["late_night"]}, venue_extra=late)
    taco = _menu(2, "$4.16 Carnitas taco", item="taco", venue_extra=late)
    taco["tags"].update(family=["taco"], daypart=["lunch", "dinner", "late_night"])
    tue = D(3, "Taco Tuesday: $1 tacos", start_time="17:00", end_time="23:00", days=[1], venue_extra=late)
    sat = D(4, "Saturday late night $5 burgers", start_time="23:00", end_time="03:00", days=[5],
            tags={"daypart": ["late_night"]}, venue_extra=late)
    rows = [on, taco, tue, sat]
    for q in ("late night food", "late night", "late night eats"):
        res = R.rank_all([dict(x) for x in rows], {"now": fri, "intent": I.parse(q, fri)})
        ids = [int(d["deal_id"], 16) for d in res["deals"]]
        assert ids == [1, 2], (q, ids)
        assert not [d for d in res["deals"] if d["at_status"] == "other_day"], q
    # only other-day deals known: nothing is padded in (the cheap food open then still is)
    res = R.rank_all([dict(x) for x in (taco, tue, sat)], {"now": fri, "intent": I.parse("late night food", fri)})
    assert [int(d["deal_id"], 16) for d in res["deals"]] == [2], res["deals"]
    # a client already shown the on-now deal: no other-day deal is promoted as "new for later"
    seen = {on["deal_id"]: {"n": 1, "last_shown": (fri - timedelta(minutes=20)).isoformat()}}
    res = R.rank_all([dict(x) for x in rows], {"now": fri, "intent": I.parse("late night food", fri), "seen": seen})
    assert not {3, 4} & {int(d["deal_id"], 16) for d in res["deals"]}, res["deals"]
    # other asks are unchanged: a happy hour ask on a weekday afternoon with nothing on still says what is coming up
    tue_pm = datetime(2026, 11, 10, 15, 0, tzinfo=NY)
    wed = D(5, "Wednesday happy hour: $5 drafts", start_time="16:00", end_time="19:00", days=[2],
            tags={"daypart": ["happy_hour"]})
    res = R.rank_all([wed], {"now": tue_pm, "intent": I.parse("happy hour", tue_pm)})
    assert [int(d["deal_id"], 16) for d in res["deals"]] == [5], res["deals"]



def test_round12_daily_row_says_its_open_days():
    """Data audit 2026-11-17 #4: a row stored as running every day at a venue whose hours show a closed day (Rondo,
    "We-Mo", closed Tuesdays) is served with its open days, not "daily"; days the source did not state, hours that
    contradict the deal, and venues open every day change nothing."""
    rondo = {"opening_hours": "We-Mo 11:30-21:00"}
    hh = {"title": "Happy hour 2:00-5:30pm daily", "start_time": "14:00", "end_time": "17:30"}
    assert R.open_weekdays(rondo) == [0, 2, 3, 4, 5, 6] and R.open_weekdays({"opening_hours": "Mo-Su 11:00-22:00"}) is None
    assert R.open_weekdays({"closed_days": [0]}) == [1, 2, 3, 4, 5, 6] and R.open_weekdays(None) is None
    assert R.schedule_text(hh, rondo) == "Wed-Mon 2-5:30pm" and R.schedule_text(hh) == "daily 2-5:30pm"
    late = {"title": "Late night 1-3am daily", "start_time": "01:00", "end_time": "03:00"}
    assert R.schedule_text(late, {"opening_hours": "Mo-Sa 17:00-03:00"}) == "daily 1-3am", "Sunday 1am rides on Saturday night"
    assert R.schedule_text({**hh, "title": "Happy hour 2-5:30pm", "tags": {"basis": ["days_unstated"]}}, rondo) == \
        "2-5:30pm, days not listed"
    assert R.schedule_text({**hh, "start_time": "22:00", "end_time": "23:30"}, rondo) == "daily 10-11:30pm", "hours contradict"
    out = R.rank([D(1, hh["title"], start_time="14:00", end_time="17:30", venue_extra=rondo)], CTX)
    assert out[0]["when"]["schedule"] == "Wed-Mon 2-5:30pm", out[0]["when"]


def test_ontology_facets_are_the_match():
    """An ask's facet ids are matched against the deal's ontology tags (dims item, cuisine, diet, deal_type,
    audience, channel; dim onto marks a tagged row); an untagged row runs the same tagger over its own words."""
    from dealfinder.atlas import intent as I, ontology as O
    t = O.tag("Oyster bar happy hour: $8 wine, coffee liqueur shots", "Not valid for students.")
    assert t["item"] == ["wine", "shot"] and t["audience"] == [] and t["cuisine"] == [], t     # a place, a flavour, a negation
    assert O.tag("$3 tacos, $6 margaritas")["cuisine"] == ["mexican"] and O.tag("$5 Tecate, $6 margaritas")["cuisine"] == []
    assert O.tag("Half off apps", venue_cuisine="pizza;italian")["cuisine"] == ["italian"]
    assert O.tag("Buy one get one free burgers")["deal_type"] == ["bogo", "free"] and O.tag("Gluten-free pie")["deal_type"] == []
    assert O.tag("10% off pickup orders", "Excluded from delivery orders.")["channel"] == ["pickup"]
    assert O.tag("$1 ramen")["item"] == ["ramen", "noodle"], "ramen is also a noodle (broader)"
    assert O.valid("item", ["wings", "slice", "bubble tea", "nope"]) == ["wing", "pizza", "boba"]
    tagged = {"onto": ["1"], "item": ["ice cream"], "deal_type": ["bogo", "free"], "category": ["dessert"]}
    scoops = D(1, "2-for-1 scoops Tuesdays", tags=tagged, **_EVERY)
    words = D(2, "$5 ice cream sundaes", **_EVERY)
    liar = D(3, "$5 drafts", tags={"item": ["ice cream"]}, **_EVERY)          # an old, wrong tag on an untagged row
    got = [d["deal_id"][-1] for d in R.rank([scoops, words, liar], {**CTX, "intent": {"items": ["ice cream"]}})]
    assert got[:2] == ["1", "2"] and "3" not in got, got
    assert R.deal_type_fit(scoops, {}, ["bogo"]) and R.deal_type_fit(scoops, {}, ["free"]) and not R.deal_type_fit(words, {}, ["bogo"])
    now = CTX["now"]
    kids = D(4, "Kids eat free with an adult entree", tags={"onto": ["1"], "audience": ["kids"], "deal_type": ["free"],
                                                              "category": ["food"]}, **_EVERY)
    student = D(5, "15% off for students with ID", **_EVERY)
    q = I.parse("kids eat free", now)
    assert q["audiences"] == ["kids"] and q["mode"] == "find"
    assert R.match_detail(kids, q)["matched"] and not R.match_detail(student, q)["matched"]
    assert R.condition_of(kids) is None and R.condition_of(student), "kids are no restriction; students only is"
    assert R.match_detail(student, I.parse("student discount", now))["matched"]
    vegan = D(6, "$10 bowls", venue_extra={"cuisine": "vegan"}, **_EVERY)
    assert R.match_detail(vegan, I.parse("vegan", now))["matched"], "a diet the venue's map cuisine states"
    # "free X": the free thing answers the ask even when it is not the title's head noun (review of #14)
    app = D(7, "Lunch special: any entree with free appetizer and free soft drink", **_EVERY)
    cup = D(8, "Free cup of coffee with any food item", **_EVERY)
    for d, ask in ((app, "free appetizer"), (cup, "free coffee")):
        q = I.parse(ask, now)
        assert R.find_item_reject(d, R.profile(d), q) is None, ask
    assert R.find_item_reject(app, R.profile(app), I.parse("appetizer", now)) == "not_head_item", "without 'free': as before"


# ---- 2026-11-18, 15-city run: empty answers although a fitting deal was stored (docs/DECISIONS.md "Answers in cities Atlas has never seen")
_SUN = datetime(2026, 11, 22, 17, 30, tzinfo=NY)          # a Sunday, 5:30pm


def test_kind_of_deal_is_a_preference_when_the_ask_names_what():
    """"half price wine" is a drinks ask (best mode) that a $7 house wine at happy hour answers, labelled "not
    percent-off"; "BOGO deals" alone still asks for BOGOs only; "bogo burgers" lists the BOGO first."""
    from dealfinder.atlas import intent as I
    q = I.parse("half price wine near me", _SUN)
    assert q["mode"] == "best" and q["items"] == ["wine"] and q["deal_types"] == ["percent_off"], q
    wine = D(1, "Happy hour 2-6pm: $5 draft beer, $7 house wine, $12 cocktails", start_time="14:00", end_time="18:00")
    md = R.match_detail(wine, q, _SUN)
    assert md["matched"] and md.get("dtype_miss") and md["fit"] < 1, md
    row = R.rank_all([wine], {"now": _SUN, "intent": q})["deals"][0]
    assert row["intent_matched"] and row["dtype_note"] == "not percent-off" and not row["note"], row
    from dealfinder.atlas import search as S
    assert S._shape(row, [], {}, slim=True)["label"] == "not percent-off", "a best-mode row's note is its label"
    # live: margarita asks answered by cocktail happy hours under `also` carried no label (slim rows dropped it)
    hh = D(11, "Daily 4-6pm social hour: 50% off appetizers and cocktails", start_time="16:00", end_time="18:00")
    res = R.rank_all([hh], {"now": _SUN, "intent": I.parse("margarita specials near me", _SUN)})
    also = res["also"] or res["deals"]
    assert S._shape(also[0], [], {}, slim=True).get("label") == "a cocktail deal, not margarita", also[0].get("note")
    half = D(2, "Half-price wine bottles", start_time="14:00", end_time="18:00")
    assert R.match_detail(half, q, _SUN)["fit"] > md["fit"], "the asked kind of deal ranks first"
    bogo_only = I.parse("bogo deals near me", _SUN)
    assert not R.match_detail(wine, bogo_only, _SUN)["matched"], "alone, the kind of deal is the whole ask"
    b = I.parse("bogo burgers", _SUN)
    rows = [D(3, "$6 burger and fries", **_EVERY), D(4, "Buy one get one free burgers", **_EVERY)]
    got = R.rank_find(rows, {"now": _SUN, "intent": b})["deals"]
    assert [x["title"] for x in got] == ["Buy one get one free burgers", "$6 burger and fries"], [x["title"] for x in got]
    assert got[1]["label"].endswith("not 2-for-1") and "not 2-for-1" not in got[0]["label"], got[1]["label"]


def test_kind_of_deal_review_of_26():
    """(review of #26, 40 asks on a copy) best mode put two "not percent-off" rows nearer than Idaho's "50% off wine"
    ahead of it; a "days not listed" BOGO went out for "50% off sushi" with no "not percent-off"; "food" made
    "kids eat free", "free food" and "BOGO food deals" preferences (15 non-BOGO lunch specials for "BOGO food deals");
    `say` led "BOGO burger deals on then:" with a $15 burger that is no BOGO."""
    from dealfinder.atlas import intent as I, search as S
    at = _SUN.replace(hour=17, minute=30)
    q = I.parse("half price wine", at)
    near = D(1, "Happy hour: $6 drafts, $9 house wine", start_time="15:00", end_time="19:00", dist=80)
    far = D(2, "50% off wine and beer", start_time="15:00", end_time="19:00", dist=500)
    got = R.rank_all([near, far], {"now": at, "intent": q})["deals"]
    assert [x["deal_id"] for x in got] == [far["deal_id"], near["deal_id"]], [x["title"] for x in got]
    nl = D(3, "House wine $9 by the glass", start_time="15:00", end_time="19:00", dist=90, channel="delivery")
    res = R.rank_all([nl], {"now": at, "intent": q})
    row = (res["deals"] + res["also"])[0]
    lab = S._shape(row, [], {}, slim=True)["label"]
    assert row["note"] == "delivery promo" and lab == "delivery promo; not percent-off", (row["note"], lab)
    for ask in ("kids eat free", "free food near me", "BOGO food deals", "any BOGO deals near me"):
        assert not R.dtype_soft(I.parse(ask, at)), ask
    for ask in ("bogo burgers", "half price wine", "two for one drinks", "free coffee"):
        assert R.dtype_soft(I.parse(ask, at)), ask
    b = I.parse("bogo burgers", at)
    raws = {"x": {"dtype_note": "not 2-for-1"}}
    d = {"id": "x", "title": "$15 burger with fries", "group": "match_now", "venue": {"name": "Pub", "distance_m": 500},
         "when": {"text": "on now", "status": "on_now"}}
    say = S._say_find([d], [], raws, {"status": "fresh"}, "here", b, 1600, False, "America/New_York", near_m=1200)
    assert say.startswith("No BOGO burger deals known within 1.2 km; other burger offers on now: "), say
    assert "not 2-for-1" in say, say
    assert S.find_group_label("match_now", b) == "Burger deals"


def test_find_mode_a_place_already_shown_yields_to_an_equal_new_one():
    """(review of #26: 11 repeat rows on the replay were another offer of a chain shown for an earlier ask, above an
    equally placed offer the client had never seen) Order only: the shown brand's offer is still served."""
    from dealfinder.atlas import intent as I
    at = _SUN.replace(hour=12, minute=30)
    q = I.parse("I'm hungry for lunch, show me the deals near me for lunch", at)
    shown = D(1, "Free small chili with $5 purchase", brand="wendys", dist=900, **_EVERY)
    w = D(2, "$3 off a $20 lunch order", brand="wendys", dist=900, **_EVERY)
    p = D(3, "$3 off a $20 lunch order", brand="papa johns", dist=1000, **_EVERY)
    seen = {shown["deal_id"]: {"n": 1, "last_shown": at.isoformat()}}
    got = [x["deal_id"] for x in R.rank_find([shown, w, p], {"now": at, "intent": q, "seen": seen})["deals"]]
    assert p["deal_id"] in got and w["deal_id"] in got and got.index(p["deal_id"]) < got.index(w["deal_id"]), got
    got0 = [x["deal_id"] for x in R.rank_find([shown, w, p], {"now": at, "intent": q})["deals"]]
    assert got0.index(w["deal_id"]) < got0.index(p["deal_id"]), "unseen, the nearer offer leads"


def test_dish_links_decide_food_or_drink_over_the_words_guess():
    """KFC's "Go Buckets ... 4 nuggets, 2 wings or 1 tender with fries" read as a drink (a bucket) by the words; its
    dish links are all food: it answers "wings for dinner" and is no "two for one drinks" row."""
    from dealfinder.atlas import intent as I
    kfc = D(5, "Go Buckets from $3.49: 4 nuggets, 2 wings or 1 tender with fries or wedges", brand="kfc",
            items=json.dumps([{"name": "go bucket (4 nuggets, 2 wings or 1 tender + fries/wedges)", "price": 3.49}]), **_EVERY)
    assert R.profile(kfc)["kinds"] == {"food"}, R.profile(kfc)["kinds"]
    at = _SUN.replace(hour=19)
    assert R.match_detail(kfc, I.parse("wings for dinner", at), at)["matched"]
    assert not R.match_detail(kfc, I.parse("two for one drinks near me", at), at)["matched"]
    assert R.ask_what(I.parse("two for one drinks near me", at)) == "drinks", "never 'food' for a drinks ask"


def test_regional_sandwich_names_are_one_dish_under_sandwich():
    """hoagie, sub, hero, grinder, footlong: one Dish ("sub") under sandwich, so "hoagie" no longer reads as any
    sandwich, and a "sandwiches" ask still finds a hoagie deal."""
    from dealfinder.atlas import intent as I, ontology as O
    for w in ("hoagie deals", "cheap subs near me", "grinders", "hero sandwich", "footlong deals"):
        assert I.parse(w, _SUN)["items"] == ["sub"], w
    hoagie = D(6, "$9 Italian hoagie", **_EVERY)
    assert R.dish_links(hoagie) == {"sub"} and O.distance("sandwich", "sub") == 1
    assert R.dish_fit(hoagie, "sandwich") and R.dish_fit(hoagie, "sub")
    assert not R.dish_links(D(7, "Military hero discount 10% off", **_EVERY)) & {"sub"}
    assert R.dish_fit(D(8, "$8 club sandwich", **_EVERY), "sub") is None, "a club sandwich is not a sub"


def test_alternatives_labels_come_from_dish_links_and_respect_the_chain_cap():
    """(B) An alternative says what it is from its own dish links (an 8-inch pizza for "pizza slices" is "a pizza
    deal", never "not pizza"; a margarita happy hour is "drinks", never "food"); a branch's own deal counts as a
    chain for the cap of 2; a chain's everyday price beyond the answer's circle is no alternative; a row this client
    was shown comes back only when nothing unseen is left."""
    from dealfinder.atlas import intent as I, search as S
    assert S.alt_what(D(9, "Weekday lunch special: 8-inch pizza with soda $10", **_EVERY)) == "pizza"
    assert S.alt_what(D(10, "Happy hour: margaritas made with premium tequila, $5 appetizers", **_EVERY)) == "drinks"
    # a side the title only mentions never names the row (label judge, first branch replay: "a salad deal")
    assert S.alt_what(D(12, "Lunch specials $9.95 entrees with rice and garden salad or soup", **_EVERY), "lunch") == "lunch"
    assert S.alt_what(D(13, "Weekday lunch combo $15: entree, soda, iced tea or coffee", **_EVERY), "lunch") == "lunch"
    at = datetime(2026, 11, 10, 12, 30, tzinfo=NY)
    q = {**I.parse("ramen near me", at), "when": at}
    # branches' own deals (chain_venue), two close by and two in the far ring: 2 chain rows at most, not 3
    branches = [D(20 + i, f"$7 lunch combo number {i}", dist=300 + 2500 * (i // 2) + 50 * i, brand=f"chain{i}",
                  start_time="11:00", end_time="15:00") for i in range(4)]
    ctx = {"now": at, "ref_now": at, "intent": q}
    got = S.alternatives(branches[:2], branches, ctx, q, at, at, True, 1600, 2500, set())
    assert len(got) == 2 and all(a["chain_venue"] for a in got), [(a["title"], a.get("chain_venue")) for a in got]
    feast = dict(title="Family feast $39.99: burgers and fries", dist=4200, tags={"basis": ["everyday_value"]}, **_EVERY)
    # (review of #33) another dish AND farther is two ways off the ask: no alternative, `say` says nothing fits
    assert not S.alternatives([], [D(30, **feast)], ctx, q, at, at, True, 1600, 2500, set())
    seen = {D(40, "$9 lunch special: soup and sandwich", start_time="11:00", end_time="15:00")["deal_id"]:
            {"n": 1, "last_shown": at.isoformat()}}
    rows = [D(40, "$9 lunch special: soup and sandwich", start_time="11:00", end_time="15:00")]
    got = S.alternatives(rows, [], {**ctx, "seen": seen}, q, at, at, True, 1600, 2500, set())
    assert got and got[0]["title"].startswith("$9 lunch special"), "a seen row rather than nothing"
    morning = datetime(2026, 11, 10, 8, 30, tzinfo=NY)
    qb = {**I.parse("breakfast burritos near me", morning), "when": morning}
    combo = D(42, "$1 off premium combo, breakfast, lunch or dinner", start_time="06:00", end_time="22:00")
    got = S.alternatives([combo], [], {"now": morning, "ref_now": morning, "intent": qb}, qb, morning, morning, True,
                         1600, 2500, set())
    assert got and got[0]["label"].startswith("not breakfast burrito: a breakfast deal"), got and got[0]["label"]
    tea = D(41, "$6 Long Island iced tea all day", start_time="11:00", end_time="15:00")
    assert not S.alternatives([tea], [], ctx, q, at, at, True, 1600, 2500, set()), "a meal's alternative is food"


def test_local_coverage_chain_cap_counts_branch_deals_and_alternatives_offer_conditions_and_next_days():
    """2026-11-19, seed-5 run. (a) The find cap of CHAIN_ROWS_MAX chain offers counted brand rows only: six chain rows
    (Sonic and Wendy's brand offers, Chuck E. Cheese, TGI Fridays, Del Taco and Applebee's branch deals) filled one
    lunch answer. (b) 20 empty answers offered no alternative: every step needed a row on the asked day, and a gated
    row beyond near_m is dropped, so Wendy's "$3 off $20+, breakfast, lunch or dinner" in the app at 2.0 km never
    showed for two breakfast asks. Now the asked thing with a condition, or on its next day, is offered, labelled."""
    from dealfinder.atlas import intent as I, search as S
    now = datetime(2026, 11, 10, 12, 30, tzinfo=NY)
    on = {"start_time": "11:00", "end_time": "16:00"}
    rows = [D(1, "$6 lunch combo at Sonic", scope="brand", brand="sonic", dist=100, venue_extra={"name": "Sonic"}, **on),
            D(2, "$7 lunch box", brand="chuckecheese", dist=200, venue_extra={"name": "Chuck E. Cheese"}, **on),
            D(3, "$8 lunch platter", brand="tgifridays", dist=300, venue_extra={"name": "TGI Fridays"}, **on),
            D(4, "$5 lunch tacos", brand="deltaco", dist=400, venue_extra={"name": "Del Taco"}, **on)]
    local = D(5, "$9 lunch special: soup and half sandwich", dist=500, **on)
    res = R.rank_find(rows + [local], {"now": now, "intent": I.parse("lunch", now), "near_m": 1600})
    chainy = [d for d in res["deals"] if d["chain"] or d["chain_venue"]]
    assert len(chainy) == R.CHAIN_ROWS_MAX and not res["chains_only"], [(d["title"], d["chain"], d["chain_venue"]) for d in res["deals"]]
    # (THE chain rule, 2026-11-19) no local row answers at all: one row per chain, and `say` is told (chains_only)
    res = R.rank_find(rows, {"now": now, "intent": I.parse("lunch", now), "near_m": 1600})
    assert len(res["deals"]) == 4 and res["chains_only"], [d["title"] for d in res["deals"]]

    # (b) breakfast at 8:30: nothing walk-in; an app offer on then at 2.0 km is offered as what it is
    morning = datetime(2026, 11, 10, 8, 30, tzinfo=NY)
    qb = {**I.parse("I'm hungry for breakfast, show me the deals near me for breakfast", morning), "when": morning}
    app = D(10, "$3 off any $20+ purchase, breakfast, lunch or dinner", scope="brand", brand="wendys", dist=2029,
            venue_extra={"name": "Wendy's"}, channel="app", tags={"gate": ["app"]}, **_EVERY)
    # (owner, 2026-11-19: "app deals are fine as long as you note that") it is an answer now, not an alternative:
    # the far ring's breakfast row, labelled as needing the app
    res = R.rank_find([app], {"now": morning, "ref_now": morning, "intent": qb, "near_m": 1600})
    assert [(d["group"], d.get("needs")) for d in res["deals"]] == [("farther", "the app")], \
        [(d["group"], d["label"]) for d in res["deals"]]
    assert res["deals"][0]["label"].startswith("farther, 2.0 km") and res["deals"][0]["label"].endswith("needs the app")
    # a Tue-Fri happy hour asked on a Saturday: "not on then: happy hour, next Tue-Fri 4-6pm, 1.8 km", never a match
    sat = datetime(2026, 11, 14, 17, 15, tzinfo=NY)
    qh = {**I.parse("where's a good happy hour around here?", sat), "when": sat}
    hh = D(11, "Happy hour Tue-Fri 4-6pm: $4 drafts, $6 wells", dist=1818, days=[1, 2, 3, 4], start_time="16:00",
           end_time="18:00")
    got = S.alternatives([], [hh], {"now": sat, "ref_now": sat, "intent": qh}, qh, sat, sat, False, None, 1600, set())
    assert got and got[0]["label"] == "not on now: happy hour, next Tue-Fri 4-6pm, 1.8 km", got and got[0]["label"]
    assert got[0]["at_status"] == "other_day" and not S.answer_fits(False, got, []), "an alternative, never a match"


# ------------------------------------------------------------------ seed-5 truth check (2026-11-19)

def test_truth_breakfast_chain_meal_answers_breakfast():
    """Denny's Triple Play ($6.99, all day; Slams and breakfast sliders among the entrees) was tagged lunch / dinner
    and never served for breakfast asks, one Denny's 0.24 km away. An all-day breakfast chain's meal deal that names
    no other dish fits breakfast; a burger deal there does not, nor the same deal at a burger chain."""
    from dealfinder.atlas import intent as I
    sun = datetime(2026, 11, 22, 8, 45, tzinfo=NY)
    dennys = {"name": "Denny's", "amenity": "restaurant", "brand_key": "dennys", "brand_kind": "breakfast"}
    tp = D(1, "Triple Play combo meals from $6.99", scope="brand", brand="dennys", dist=243, venue_extra=dennys,
           items=[{"name": "triple play combo meal", "price": 6.99}], deal_type="price_point",
           tags={"daypart": ["lunch", "dinner", "late_night"], "basis": ["bundle_price", "hours_unstated"]}, **_EVERY)
    assert R.morning_ok(tp, tp["venue"]) and R.daypart_match(tp, ["breakfast"], sun.date(), tp["venue"])
    assert R.time_status(tp, tp["venue"], sun, sun)["status"] == "on_now"
    q = I.parse("I'm hungry for breakfast, show me the deals near me for breakfast", sun)
    res = R.rank_find([tp], {"now": sun, "ref_now": sun, "intent": q, "near_m": 1600})
    assert [d["title"] for d in res["deals"]] == [tp["title"]], res["deals"]
    burger = D(2, "$8 Bacon Slamburger with fries", scope="brand", brand="dennys", venue_extra=dennys, **_EVERY)
    assert not R.breakfast_chain_meal(burger, burger["venue"]) and not R.morning_ok(burger, burger["venue"])
    lunch = D(3, "Lunch/dinner beverage bundle for $11.99", scope="brand", brand="ihop", venue_extra=dennys, **_EVERY)
    assert not R.breakfast_chain_meal(lunch, lunch["venue"]), "a meal deal named for lunch or dinner is not breakfast"
    mcd = dict(tp, venue={**dennys, "name": "McDonald's", "brand_key": "mcdonalds", "brand_kind": "burger"})
    assert not R.morning_ok(mcd, mcd["venue"])


def test_truth_meal_service_hours_are_a_menu_price():
    """Hawkins Pac-Out's "$8.30 breakfast burritos during breakfast hours" led a breakfast answer as a deal: its
    window is when breakfast is served, not a discount. It reads as a menu price; a breakfast special does not."""
    h = D(1, "$8.30 breakfast burritos during breakfast hours", start_time="07:00", end_time="11:00", days=[5, 6],
          tags={"basis": ["time_limited"]}, items=[{"name": "breakfast burrito", "price": 8.3}])
    assert R.meal_hours_only(h) and R.menu_price_of(h) and "time_limited" not in R._basis(h)
    for t in ("$5 breakfast special during breakfast hours", "$2 off breakfast burritos during breakfast hours",
              "$8 breakfast burritos, 7-11am"):
        x = D(2, t, start_time="07:00", end_time="11:00", tags={"basis": ["time_limited"]})
        assert not R.meal_hours_only(x) and not R.menu_price_of(x), t
    reg = D(3, "$6 breakfast burritos during breakfast hours", tags={"basis": ["time_limited"]},
            items=[{"name": "breakfast burrito", "price": 6.0, "regular_price": 9.0}])
    assert not R.meal_hours_only(reg), "a regular price beside it is a discount"


def test_truth_opening_hours_slip_of_twelve_hours():
    """TASTE's map hours "Mo-Sa 10:00-19:00; Su 10:00-04:00" (4pm meant) made its 4pm-to-close happy hour "on" at
    5:30pm on a Sunday. A morning opening that 'closes' at 1-6am on one day, when every other day closes by 10pm, is
    read as pm; a real late venue keeps its hours."""
    spec = "Mo-Sa 10:00-19:00; Su 10:00-04:00"
    assert R._day_spans(spec, 6) == ((600, 960),) and R._day_spans(spec, 0) == ((600, 1140),)
    assert R._day_spans("Mo-Su 10:00-04:00", 6) == ((600, 1680),)
    assert R._day_spans("Mo-Th 10:00-22:00; Fr-Su 10:00-02:00", 5) == ((600, 1560),)
    # (review) real late Saturdays: weekdays to 10pm, an explicit 26:00, other days open-ended
    assert R._day_spans("Mo-Fr 08:00-22:00; Sa 11:00-01:30; Su 11:00-22:00", 5) == ((660, 1530),)
    assert R._day_spans("Mo-Fr 10:00-19:50; Sa 10:00-26:00; Su 10:00-19:50", 5) == ((600, 1560),)
    assert R._day_spans("Mo 16:00+; Tu-Th 14:00+; Fr 12:00+; Sa 11:00-02:00; Su 09:30+", 5) == ((660, 1560),)
    sun = datetime(2026, 11, 22, 17, 30, tzinfo=NY)
    hh = D(1, "$4 draft beer and wine at happy hour, 4pm until close daily", start_time="16:00", end_time=None,
           deal_type="happy_hour", venue_extra={"name": "TASTE", "opening_hours": spec})
    st = R.time_status(hh, hh["venue"], sun, sun)
    assert st is None or st["status"] not in ("on_now", "on_then", "starts_soon"), st


def test_truth_brand_deals_need_the_venue_name_to_agree():
    """Ike's Love & Sandwiches (Fort Collins) is tagged brand=subway on the map and was served Subway's Sub of the
    Day. A brand deal attaches only to a branch (chain_offers.is_branch: a chain of the seed list or registry whose
    every distinctive name word the venue's own name carries); a registry alias key ("blimpie america sub shop")
    reaches the chain's deals. (2026-11-19, chain table PR: one definition, no name-less fallback.)"""
    sod = {"deal_id": "s1", "scope": "brand", "brand_key": "subway", "title": "$4.99 sub of the day"}
    ikes = {"venue_id": "v1", "name": "Ike's - Fort Collins (CSU)", "brand_key": "subway", "distance_m": 100}
    sub = {"venue_id": "v2", "name": "Subway", "brand_key": "subway", "distance_m": 600}
    got = R.attach_brand_deals([sod], [ikes, sub])
    assert [d["venue"]["venue_id"] for d in got] == ["v2"], got
    assert R.attach_brand_deals([sod], [ikes]) == []
    md = {"deal_id": "b1", "scope": "brand", "brand_key": "blimpie", "title": "$7.99 meal deal"}
    bl = {"venue_id": "v3", "name": "Blimpie America's Sub Shop", "brand_key": "blimpie america sub shop", "distance_m": 900}
    got = R.attach_brand_deals([md], [bl])
    assert [d["venue"]["venue_id"] for d in got] == ["v3"]
    for name, names in (("Pizza Hut Express", ["Pizza Hut"]), ("DQ Grill & Chill", ["Dairy Queen", "DQ Grill & Chill"]),
                        ("Popeye's", ["Popeyes"]), ("Church's Chicken", ["church texas chicken", "Church's Chicken"]), ("スターバックス", ["Starbucks"]),
                        ("Rally's", ["Checkers & Rally's", "Rally's"]), ("Burger Chain", ["burgerchain"]),
                        ("Häagen-Dazs", ["haagen dazs"]), ("Cosi", ["così"]), ("Shoo Loong Kan", ["小龙坎火锅"]),
                        ("KFC/Taco Bell", ["taco bell", "Taco Bell"]), ("Dunkin'/Baskin-Robbins", ["baskin robbins"])):
        assert R.brand_name_agrees(name, names), (name, names)
    for name, names in (("Haydee's Restaurant", ["Hardee's"]), ("PJ's Sandwiches", ["Papa John's"])):
        assert not R.brand_name_agrees(name, names), (name, names)


def test_truth_far_ring_answers_when_nothing_near_fits():
    """Corona and Columbus: Taco Bell's Luxe Box at 2.2-2.5 km fitted lunch and dinner asks but was never offered:
    an app or sign-up row used up a chain slot and the far ring came after other days' rows. Now the far ring comes
    right after the near groups, is never capped or hidden as seen when nothing near fits, and a gated row does not
    use a chain slot."""
    from dealfinder.atlas import intent as I
    sun = datetime(2026, 11, 22, 19, 0, tzinfo=NY)
    q = I.parse("I'm hungry for dinner, show me the deals near me for dinner", sun)
    near = D(1, "Triple Treat Box: 2 medium pizzas from $21.99", scope="brand", brand="pizzahut", dist=900,
             venue_extra={"name": "Pizza Hut"}, **_EVERY)
    signup = D(2, "Free burger for new members with $1 purchase", scope="brand", brand="carlsjr", dist=1000,
               venue_extra={"name": "Carl's Jr."}, tags={"gate": ["new_customer"]}, **_EVERY)
    luxe = D(3, "Luxe Box $5 Classic, $7 Supreme, $9 Discovery", scope="brand", brand="tacobell", dist=2206,
             venue_extra={"name": "Taco Bell"}, **_EVERY)
    other = D(4, "20 wings for $20 every Wednesday", dist=900, days=[2], **_EVERY)
    res = R.rank_find([near, signup, luxe, other], {"now": sun, "ref_now": sun, "intent": q, "near_m": 1600})
    groups = [(d["title"][:12], d["group"]) for d in res["deals"]]
    assert ("Luxe Box $5 ", "farther") in groups, groups
    assert other["deal_id"] not in {d["deal_id"] for d in res["deals"]}
    assert [d["deal_id"] for d in res["other_day"]] == [other["deal_id"]]        # (2026-12-22) set apart, not a row
    # nothing near fits: the far ring row is served even when this client saw it for another ask
    seen = {luxe["deal_id"]: {"n": 1, "last_shown": (sun - timedelta(hours=6)).isoformat()}}
    res = R.rank_find([luxe, other], {"now": sun, "ref_now": sun, "intent": q, "near_m": 1600, "seen": seen})
    assert res["deals"] and res["deals"][0]["group"] == "farther", [(d["title"], d["group"]) for d in res["deals"]]
    # (review) the far ring's chain rows have their own cap: four far chains (Fort Worth) give two on the first page
    fars = [D(10 + j, f"${5 + j} combo meal with fries and a drink", scope="brand", brand=f"chain{j}", dist=2100 + 100 * j,
              venue_extra={"name": f"Chain {j}"}, **_EVERY) for j in range(4)]
    res = R.rank_find(fars + [other], {"now": sun, "ref_now": sun, "intent": q, "near_m": 1600})
    assert [d["group"] for d in res["deals"]].count("farther") == 2, [(d["title"], d["group"]) for d in res["deals"]]
    # an everyday price shown before comes back when only other days' rows are left (Blimpie's $7.99 meal deal)
    bl = _menu(5, "$7.99 featured sub, chips and drink meal deal", basis="standing_value_menu", dist=915)
    seen = {bl["deal_id"]: {"n": 1, "last_shown": (sun - timedelta(hours=6)).isoformat()}}
    res = R.rank_find([bl, other], {"now": sun, "ref_now": sun, "intent": q, "near_m": 1600, "seen": seen})
    assert res["deals"] and res["deals"][0]["deal_id"] == bl["deal_id"], [(d["title"], d["group"]) for d in res["deals"]]


def test_truth_a_dated_season_is_not_a_condition():
    """Casey's "40% off any pizza every Saturday during college football season", stored with its end date, was
    served as conditional ("when a game is on"). With an end date the season is a dated run; without one, and for a
    game day, the condition stands."""
    c = D(1, "40% off any pizza every Saturday during college football season", days=[5], valid_to="2027-01-02", **_EVERY)
    assert R.condition_of(c) is None
    assert R.condition_of(dict(c, tags={"gate": ["conditional"]})) is None, "ingest's gate for the same words"
    assert R.condition_of(dict(c, valid_to=None)) and R.condition_of(D(2, "$5 pints during Padres home games", **_EVERY))


# ------------------------------------------------------------------ seed 6 (2026-11-19)

def _jc_sandwich_rows():
    every = dict(_EVERY)
    std = {"basis": ["standing_value_menu"]}
    return [D(1, "BOGO available on burgers and sandwiches from $6.49 to $9.49", scope="brand", brand="checkers",
              dist=1597, venue_extra={"name": "Checkers"}, **every),
            D(2, "$5.99 egg sandwich", dist=716, tags={"basis": ["everyday_value"]},
              venue_extra={"opening_hours": "Mo-Su 07:00-20:00"}, **every),
            D(3, "2 or more eligible items from $6.99 each (pizza, sandwiches, wings, sides, desserts)", scope="brand",
              brand="papajohns", dist=286, tags=std, venue_extra={"name": "Papa Johns Pizza"}, **every),
            D(4, "$4.99 sub of the day and $6.99 meal of the day", scope="brand", brand="subway", dist=1308, tags=std,
              venue_extra={"name": "Subway"}, **every),
            D(5, "Combo savings meals from $9.29 (crispy cheesy bacon clucker) to $16.99 (10pc classic wings)",
              scope="brand", brand="checkers", dist=1597, tags=std, venue_extra={"name": "Checkers"}, **every),
            D(6, "$7.99 featured sub + chips + regular drink, every day of the week", scope="brand", brand="blimpie",
              dist=2197, tags=std, venue_extra={"name": "Blimpie"}, **every)]


def test_seed6_the_chain_rule_one_cap_per_answer_one_row_per_chain():
    """Jersey City "best deal on sandwiches": 5 chain rows of 6 (Checkers twice, Papa John's, Subway, Blimpie at
    2.2 km). Chain offers ON the asked item escaped the cap, the far ring had a cap of its own and a chain could have
    two rows. Now one rule: at most CHAIN_ROWS_MAX chain rows, one per chain; lifted only where no local deal exists."""
    from dealfinder.atlas import intent as I
    now = datetime(2026, 11, 21, 12, 15, tzinfo=NY)
    q = I.parse("best deal on sandwiches near me", now)
    res = R.rank_find(_jc_sandwich_rows(), {"now": now, "ref_now": now, "intent": q, "near_m": 1600})
    ids = [int(d["deal_id"], 16) for d in res["deals"]]
    chainy = [d for d in res["deals"] if R.chain_key(d)]
    assert len(chainy) == R.CHAIN_ROWS_MAX and len({R.chain_key(d) for d in chainy}) == len(chainy), ids
    assert 2 in ids and 5 not in ids and 6 not in ids, ("the local row stays; no second Checkers, no far chain", ids)
    assert 4 in ids and 3 not in ids, ("a sub of the day is a sandwich deal before a mix-and-match of everything", ids)
    assert not res["chains_only"]
    # `also` counts too: Jersey City "wings" kept two chain rows in `deals` and added two "a chicken deal, not wing"
    wn = datetime(2026, 11, 21, 18, 30, tzinfo=NY)
    wings = [D(30 + i, f"{t}", scope="brand", brand=b, dist=400 + 100 * i, venue_extra={"name": b.title()}, **_EVERY)
             for i, (t, b) in enumerate([("$10 for 10 wings", "wingco"), ("$12 wings and fries", "wingtown"),
                                         ("$8 chicken strips meal", "dq"), ("6 chicken tenders for $10", "popeyes")])]
    wings.append(D(40, "$9 burger and fries", dist=300, **_EVERY))
    res = R.rank_find(wings, {"now": wn, "ref_now": wn, "intent": I.parse("best deal on wings near me", wn), "near_m": 1600})
    assert sum(1 for d in res["deals"] + res["also"] if R.chain_key(d)) <= R.CHAIN_ROWS_MAX, \
        [(d["title"], d.get("note")) for d in res["deals"] + res["also"]]
    # best mode, same rule: a drinks ask with six chain happy hours and one local one
    hh = [D(10 + i, "$5 drafts and $6 wells", brand=f"chain{i}", dist=200 + 50 * i, venue_extra={"name": f"Chain {i}"})
          for i in range(5)] + [D(20, "$4 drafts", dist=900)]
    r = R.rank_all(hh, {**CTX, "intent": {"categories": ["drinks"]}})
    assert sum(1 for d in r["deals"] + r["chains"] if R.chain_key(d)) == R.CHAIN_ROWS_MAX, \
        [(d["title"], d["venue"]["name"]) for d in r["deals"]]
    # (review of #33) the cap is for crowding, not for the answer: three burger chains' burger deals on now nearby,
    # and only a sushi happy hour local, all three answer "cheap burgers" (capped, Norfolk showed two and said "Only
    # 2 burger deals known"); a chain row that is not the asked item still counts against the 2, and what the rule
    # holds back is still counted (chains_held)
    lunch = datetime(2026, 11, 21, 12, 30, tzinfo=NY)
    burgers = [D(50 + i, t, scope="brand", brand=b, dist=500 + 100 * i, venue_extra={"name": b.title()}, **_EVERY)
               for i, (t, b) in enumerate([("$7.99 Dave's Single burger combo", "wendys"),
                                           ("$8 Quarter Pounder burger meal", "mcdonalds"),
                                           ("$5 Whopper burger deal", "burgerking"), ("$6 chicken sandwich meal", "popeyes")])]
    burgers.append(D(60, "Happy hour: half-price sushi rolls", dist=300, start_time="16:00", end_time="19:00"))
    res = R.rank_find(burgers, {"now": lunch, "ref_now": lunch, "intent": I.parse("cheap burgers near me", lunch),
                                "near_m": 1600})
    got = {d["venue"]["brand_key"] for d in res["deals"] if R.chain_key(d)}
    assert {"wendys", "mcdonalds", "burgerking"} <= got and len(got) <= R.CHAIN_ROWS_CEIL, got
    res = R.rank_find(burgers, {"now": lunch, "ref_now": lunch, "intent": I.parse("lunch deals", lunch), "near_m": 1600})
    assert sum(1 for d in res["deals"] if R.chain_key(d)) == R.CHAIN_ROWS_MAX and res["chains_held"] == 2, \
        ([d["title"] for d in res["deals"]], res["chains_held"])


def test_seed6_labels_count_only_the_asked_dish_and_spell_plurals():
    """"2 or more eligible items ... (pizza, sandwiches" was labelled "for 2 sandwichs", and "(10pc classic wings"
    made a Checkers clucker "for 10 sandwichs"."""
    from dealfinder.atlas import intent as I
    rows = {int(d["deal_id"], 16): d for d in _jc_sandwich_rows()}
    q = I.parse("sandwiches", datetime(2026, 11, 21, 12, 15, tzinfo=NY))
    for i in (3, 5):
        lab = R.everyday_label(rows[i], R.profile(rows[i]), q)
        assert "for 2" not in lab and "for 10" not in lab and "sandwichs" not in lab, lab
    wings = R.everyday_label(rows[5], R.profile(rows[5]), I.parse("wings", datetime(2026, 11, 21, 18, tzinfo=NY)))
    assert "sandwich" not in wings, wings
    assert R._plural("sandwich") == "sandwiches" and R._plural("taco") == "tacos" and R._plural("wings") == "wings"
    from dealfinder.atlas.intent import pattern_for
    assert R.list_only(rows[3]["title"], [pattern_for("sandwich")]) and not R.list_only(rows[4]["title"], [pattern_for("sandwich")])


def test_seed6_soft_drinks_lunch_combos_and_bagel_brew_are_not_bar_drinks_or_happy_hour():
    """A food value menu with a "value drink" answered "drink specials" and "two for one drinks" (Checkers), "Two
    sopes + 20 oz soda" answered "cheap drink", "Lunch combos: pizza & soda ... Mon-Fri 11am-4pm" answered "happy
    hour", and Bruegger's "bagel & brew combo" (iced coffee) linked to beer."""
    from dealfinder.atlas import intent as I
    sat = datetime(2026, 11, 21, 17, 0, tzinfo=NY)
    vm = D(1, "Cha-ching value menu from $1.99: burgers, hot dog, fries, chicken bites, apple pie, value drink",
           items=[{"name": "all american cheeseburger", "price": 1.99}, {"name": "value drink", "price": 1.99}],
           tags={"category": ["drinks", "food"]}, **_EVERY)
    soda = D(2, "Two sopes + 20 oz soda", tags={"category": ["drinks", "food"]}, **_EVERY)
    beer = D(3, "$5 drafts", **_EVERY)
    for d in (vm, soda):
        assert not R.match_detail(d, I.parse("drink specials near me", sat), sat)["matched"], d["title"]
        assert not R.profile(d)["alcohol"], d["title"]
    assert R.match_detail(beer, I.parse("drink specials near me", sat), sat)["matched"]
    lunch = D(4, "Lunch combos: pizza & soda $10.25, pizza & salad $16.50", start_time="11:00", end_time="16:00",
              days=[0, 1, 2, 3, 4])
    hh = D(5, "Happy hour: $5 pizza slices", start_time="11:00", end_time="16:00", days=[0, 1, 2, 3, 4])
    mon = datetime(2026, 11, 23, 17, 0, tzinfo=NY)
    assert not R.daypart_match(lunch, ["happy_hour"], mon.date()) and R.daypart_match(hh, ["happy_hour"], mon.date())
    bagel = D(6, "$6 bagel & brew combo: bagel with cream cheese plus a large flavored iced coffee", **_EVERY)
    assert R.dish_fit(bagel, "beer") is None and R.dish_fit(D(7, "$4 craft brews", **_EVERY), "beer")


def test_seed6_item_asks_keep_their_alternatives_on_a_repeat_and_offer_the_broader_dish():
    """Seven breakfast item asks (omelettes, avocado toast, hash browns ...) re-asked by their client came back empty
    with no alternative, while the breakfast ask beside them had one: the alternatives read the meal's rows with the
    first page's filler rule, which leaves off prices the client was shown (Einstein's $8 breakfast and brew), and
    Bruegger's "bagel & brew" combo read as beer, so it was dropped as a drinks row. Now the alternatives read the whole
    order, take a shown row only when nothing unseen is left, and try the asked dish's own parents first (Dish DAG)."""
    from dealfinder.atlas import intent as I, search as S
    m = datetime(2026, 11, 23, 8, 30, tzinfo=NY)
    oh = {"opening_hours": "Mo-Su 06:00-15:00"}
    br = D(1, "$6 bagel & brew combo: bagel with cream cheese plus a large flavored iced coffee", brand="brueggers",
           dist=1016, tags={"basis": ["standing_value_menu"]}, venue_extra={**oh, "name": "Bruegger's"}, **_EVERY)
    ei = D(2, "$8 breakfast and brew deal", brand="einstein", dist=761, tags={"basis": ["standing_value_menu"]},
           venue_extra={**oh, "name": "Einstein Bros"}, **_EVERY)
    app = D(3, "$1 off premium combo for breakfast, lunch or dinner", scope="brand", brand="wendys", dist=900,
            venue_extra={"name": "Wendy's"}, channel="app", tags={"gate": ["app"]}, **_EVERY)
    seen = {d["deal_id"]: {"n": 1, "last_shown": (m - timedelta(minutes=10)).isoformat()} for d in (br, ei)}
    qb = I.parse("breakfast deals", m)
    first = R.rank_find([br, ei, app], {"now": m, "ref_now": m, "intent": qb, "seen": seen, "near_m": 1600})
    whole = R.rank_find([br, ei, app], {"now": m, "ref_now": m, "intent": qb, "seen": seen, "near_m": 1600, "paging": True})
    # (owner, 2026-11-19) Wendy's app offer is an answer now (labelled), so the shown prices stay off the first page
    assert not [d for d in first["deals"] if d["group"] == "everyday"], "the first page leaves off a shown price"
    assert [d.get("needs") for d in first["deals"]] == ["the app"], [(d["title"], d["group"]) for d in first["deals"]]
    assert {1, 2} <= {int(d["deal_id"], 16) for d in whole["deals"]}, "the whole order keeps both"
    q = {**I.parse("I want omelettes for breakfast, any deals?", m), "when": m}
    got = S.alternatives([br, ei, app], [], {"now": m, "ref_now": m, "intent": q, "seen": seen}, q, m, m, True, 1600, 2500, set())
    assert got and got[0]["alt"] == "broader" and got[0]["label"].startswith("not omelette: a "), [g["label"] for g in got]
    # (owner, 2026-11-19) the app offer is a breakfast deal like any other, labelled: unseen, it comes before the
    # shown prices
    assert got[0].get("needs") == "the app" and not any(g["group"] == "gated" for g in got), \
        ("an unseen app breakfast deal, labelled, before shown prices", [g["label"] for g in got])
    # (review of #33) another dish AND a condition (or AND another meal) is two ways off the ask: nothing offered.
    # (owner, 2026-11-19) needing the app is no longer such a condition: it is said on the row
    alt = S.alternatives([app], [], {"now": m, "ref_now": m, "intent": q}, q, m, m, True, 1600, 2500, set())
    assert [a.get("needs") for a in alt] == ["the app"], [a["label"] for a in alt]
    assert alt[0]["label"].endswith("; needs the app"), alt[0]["label"]       # (review of #34) said in the label too
    # the broader dish by the DAG: no birria taco deal, but a taco deal on then is offered as what it is (at 8:30 a
    # taco is not on yet: "not breakfast taco: a lunch deal, later today" would be two ways off the ask, so nothing)
    tacos = D(4, "$2 street tacos all day", dist=600, venue_extra={"opening_hours": "Mo-Su 07:00-22:00", "cuisine": "mexican"},
              **_EVERY)
    ev = datetime(2026, 11, 23, 18, 30, tzinfo=NY)
    qt = {**I.parse("birria tacos near me", ev), "when": ev}
    got = S.alternatives([tacos], [], {"now": ev, "ref_now": ev, "intent": qt}, qt, ev, ev, True, 1600, 2500, set())
    assert got and got[0]["alt"] == "broader" and got[0]["label"].startswith("not birria taco: a ") and \
        "taco deal, on now" in got[0]["label"], [g["label"] for g in got]
    qb = {**I.parse("best deal on breakfast tacos near me", m), "when": m}
    got = S.alternatives([tacos], [], {"now": m, "ref_now": m, "intent": qb}, qb, m, m, True, 1600, 2500, set())
    assert not got, [g["label"] for g in got]


def test_seed6_a_dated_promo_is_not_a_standing_menu():
    """Dairy Queen's "$8 Meal Deal ... through Nov 29" (basis standing_value_menu AND time_limited, valid_to) was served
    as an on-now deal and flagged standing_menu at once."""
    dq = D(1, "$8 Meal Deal: cheeseburger or chicken strips, fries, drink and sundae", valid_to="2026-11-29",
           tags={"basis": ["bundle_price", "standing_value_menu", "time_limited"]}, **_EVERY)
    assert not R.is_standing(dq)
    assert R.is_standing(D(2, "Luxe value menu: items from $1.39 to $2.99 each", tags={"basis": ["standing_value_menu"]}, **_EVERY))


def test_chain_lifecycle_serving_misses_of_seed_6():
    """(2026-11-19, seed-6 truth) A pick-from list priced per choice answers each listed dish (Papa John's Pairings for
    "cheap wings"; Panera's "half salads" still is no salad price); an everyday price at a place that opens later is
    not on at the asked time (NYC's baklava, opening 11:30, led an 8:30 croissant ask); a shown price comes back when
    only the far ring would answer (Seattle hid Subway's Sub of the Day behind happy hours 1.6-1.8 km away)."""
    noon = datetime(2026, 11, 27, 12, 0, tzinfo=NY)
    pj = D(1, "2 or more eligible items from $6.99 each (pizza, sandwiches, wings, sides, desserts)", scope="brand",
           brand="papa johns", dist=1282, venue_extra={"name": "Papa John's", **_OPEN},
           tags={"basis": ["standing_value_menu"], "item": ["pizza", "wing"]}, **_EVERY)
    got = _find([pj], "where can I get cheap wings for lunch?", noon)["deals"]
    assert [d["deal_id"] for d in got] == [pj["deal_id"]], [(d["title"], d["group"]) for d in got]
    m = datetime(2026, 11, 21, 8, 30, tzinfo=NY)
    bak = _menu(2, "$3.95 Baklava", item="pastry", venue_extra={"opening_hours": "Mo-Su 11:30-22:00"})
    got = _find([bak], "cheap croissants near me", m)["deals"]
    assert all(d["group"] != "everyday" for d in got), [(d["group"], d["label"]) for d in got]
    assert all("everyday price" in d["label"] for d in got if d["group"] == "match_later"), [d["label"] for d in got]
    eve = datetime(2026, 11, 23, 19, 30, tzinfo=NY)
    sub = D(3, "$4.99 sub of the day and $6.99 meal of the day", scope="brand", brand="subway", dist=1291,
            venue_extra={"name": "Subway", "opening_hours": "Mo-Su 09:00-21:00"},
            tags={"basis": ["standing_value_menu", "bundle_price"], "daypart": ["lunch", "dinner"], "item": ["sandwich"]}, **_EVERY)
    hh = D(4, "$2 off all food items", dist=1616, start_time="20:00", end_time=None, venue_extra={"opening_hours": "Mo-Su 11:00-23:00"},
           tags={"daypart": ["dinner", "happy_hour"], "category": ["food"]})
    from dealfinder.atlas import intent as I
    seen = {sub["deal_id"]: {"n": 1, "last_shown": (eve - timedelta(hours=6)).isoformat()}}
    res = R.rank_find([sub, hh], {"now": eve, "intent": I.parse("I'm hungry for dinner, show me the deals near me for dinner", eve),
                                  "seen": seen, "near_m": 1600})
    assert res["deals"] and res["deals"][0]["deal_id"] == sub["deal_id"], [(d["title"], d["group"]) for d in res["deals"]]


def test_seed7_one_diner_before_a_family_feast_unless_the_ask_is_for_a_group():
    """IHOP's $39.99 Family Feast led three breakfast answers while its $7 Breakfast Faves combo sat behind it: a
    party-size offer (ontology `party` dish) follows one diner's offer, unless the ask says family / group."""
    from dealfinder.atlas import intent as I
    morning = datetime(2026, 11, 21, 8, 15, tzinfo=NY)
    ihop = {"name": "IHOP", "opening_hours": "Mo-Su 07:00-22:00"}
    feast = D(1, "Family feasts $39.99: breakfast, buttermilk crispy chicken or steakburgers", scope="brand", brand="ihop",
              dist=700, venue="ihop1", venue_extra=ihop, items=[{"name": "breakfast family feast", "price": 39.99}],
              tags={"basis": ["bundle_price"], "daypart": ["breakfast", "lunch", "dinner"]}, **_EVERY)
    faves = D(2, "Breakfast Faves Combo: 2 pancakes, 2 eggs, 2 bacon or sausage for $7.00", scope="brand", brand="ihop",
              dist=700, venue="ihop1", venue_extra=ihop, items=[{"name": "breakfast faves combo", "price": 7.0}],
              tags={"basis": ["bundle_price"], "daypart": ["breakfast"]}, **_EVERY)
    assert R.profile(feast)["party"] and not R.profile(faves)["party"]
    got = _find([feast, faves], "I'm hungry for breakfast, show me the deals near me for breakfast", morning)["deals"]
    assert got and got[0]["deal_id"] == faves["deal_id"], [d["title"] for d in got]
    grp = _find([feast, faves], "family breakfast deals for the family", morning)
    assert I.parse("family breakfast deals for the family", morning)["group"]
    assert any(d["deal_id"] == feast["deal_id"] for d in grp["deals"]), [d["title"] for d in grp["deals"]]
    for t, party in (("Bucket meal for 4: 8 pc chicken, 2 large sides", True), ("$7 box feast: sandwich, fries, drink", False),
                     ("Party pack of 30 wings $49.99", True), ("Feeds 4: two large pizzas", True), ("$5 burger combo", False),
                     # (review of #36) priced per person, one diner can order it: not a table's offer
                     ("Fratelli Feast 3-course set menu for $59 per person", False), ("Family-style dinner $43", False),
                     ("Christmas lunch three-course festive feast $45 per person", False),
                     ("Large 2-topping pizza $12.99", False), ("A dozen wings for $10", False), ("Wings sampler $15", False)):
        assert R.profile(D(9, t, **_EVERY))["party"] is party, t
    # two pies at one price are no party offer by the Dish links (tried in the review, a demoted box lost its chain
    # slot and with it two s7 truth hits: the slots still go by the links), but who it feeds is typed by the one rule
    # for every row since 2026-11-21 (chain_offers.serves_of; before, only chain table rows carried it)
    for t in ("Triple Treat Box: 2 medium pizzas, breadsticks, cinnamon sticks from $21.99",
              "Mix & match: 2 or more medium pizzas $6.99 each"):
        p = R.profile(D(9, t, **_EVERY))
        assert not p["party_links"] and p["party"], t
    # (review of #36) an ask for two wants the offer for two: "dinner for two" and "date night" are group asks
    for ask in ("dinner for two near me", "date night dinner deals", "dinner deals for 2"):
        assert I.parse(ask, morning)["group"], ask
    # (review of #36) and the party Dish is no ask item: "family dinner deals" was read as the item "family meal" and
    # answered with no deals in Midtown (main: 15)
    for ask in ("family dinner deals near me", "dinner for two near me"):
        p = I.parse(ask, morning)
        assert "family meal" not in p["items"] and p["meal"] == "dinner" and p["group"], (ask, p["items"], p["meal"])


def test_seed7_counts_in_labels_belong_to_the_asked_dish():
    """McDonald's "Meal deals from $5: mcdouble or mcchicken with 4 pc nuggets" was labelled "from $5 for 4 burgers"."""
    from dealfinder.atlas import intent as I
    q = I.parse("best deal on burgers near me", datetime(2026, 11, 22, 19, 0, tzinfo=NY))
    row = D(1, "Meal deals from $5: mcdouble or mcchicken with 4 pc nuggets, small fries, small drink", scope="brand",
            brand="mcdonalds", items=[{"name": "mcdouble or mcchicken with 4 pc nuggets", "price": 5.0}], **_EVERY)
    lab = R.everyday_label(row, R.profile(row), q)
    assert "for 4" not in lab, lab
    tacos = D(2, "3 soft tacos for $12", items=[{"name": "soft tacos", "price": 12.0}], **_EVERY)
    assert "for 3 tacos" in R.everyday_label(tacos, R.profile(tacos), I.parse("tacos", datetime(2026, 11, 22, 12, tzinfo=NY)))


def test_seed7_the_asked_item_in_the_far_ring_keeps_its_chain_slot():
    """Macon "burgers": Wendy's Dave's Single combo (1.7 km, on then, shown at lunch) lost its chain slot to McDonald's
    and Checkers everyday prices beside it: the asked item on then counts as on-item in the far ring too."""
    from dealfinder.atlas import intent as I
    eve = datetime(2026, 11, 22, 19, 0, tzinfo=NY)
    v = {"opening_hours": "Mo-Su 06:00-23:00"}
    wendy = D(1, "Dave's single, small fry and small drink combo for $7.99, limited time", scope="brand", brand="wendys",
              dist=1688, venue="w", venue_extra={**v, "name": "Wendy's"}, items=[{"name": "dave's single combo", "price": 7.99}],
              tags={"basis": ["time_limited"]}, **_EVERY)
    mcd = D(2, "Meal deals from $5: mcdouble or mcchicken with 4 pc nuggets, small fries", scope="brand", brand="mcdonalds",
            dist=1718, venue="m", venue_extra={**v, "name": "McDonald's"}, tags={"basis": ["standing_value_menu"]}, **_EVERY)
    chk = D(3, "Burger combo meals from $9.29", scope="brand", brand="checkers", dist=1663, venue="c",
            venue_extra={**v, "name": "Checkers"}, tags={"basis": ["standing_value_menu"], "item": ["burger"]}, **_EVERY)
    seen = {wendy["deal_id"]: {"n": 1, "last_shown": (eve - timedelta(hours=6)).isoformat()}}
    res = R.rank_find([wendy, mcd, chk], {"now": eve, "intent": I.parse("best deal on burgers near me", eve), "seen": seen,
                                          "near_m": 1600})
    assert any(d["deal_id"] == wendy["deal_id"] for d in res["deals"]), [(d["title"], d["group"]) for d in res["deals"]]

def test_seed7_drink_discount_law_is_said_where_it_applies():
    """Anchorage's "two for one drinks" asks were empty with no reason: Alaska law bars drink prices below the regular
    week's (AS 04.16.015). ontology.json drink_discount_law names the clear cases, each with its citation."""
    from dealfinder.atlas import ontology as O
    for e in O.DRINK_LAW.values():
        # (2026-11-20) a state listed only for its happy-hour rule (`happy_hour`, no `bans`) has no ask sentence
        assert (e["say"] or (not e["bans"] and e.get("happy_hour"))) and e["source"].startswith("https://") and e["read"] and \
            set(e["bans"]) <= {"bogo", "percent_off"}, e
        # (review of #36) the sentence says what the law restricts, never that no deal exists here
        assert not re.search(r"not offered|no deals?\b|none here", e["say"], re.I), e["say"]
    assert "AS 04.16.015" in O.drink_law(61.2156, -149.9256, ["bogo"])["say"]  # Anchorage
    assert "unofficial" in O.DRINK_LAW["AK"]["say"]                              # single secondary source: said so
    assert O.drink_law(40.76, -111.89, ["percent_off"])["state"] == "UT"         # Salt Lake City
    assert O.drink_law(35.22, -80.84, ["bogo"])["state"] == "NC"                 # Charlotte
    assert O.drink_law(39.77, -86.16, ["bogo"]) and not O.drink_law(39.77, -86.16, ["percent_off"])   # Indiana: 2-for-1 only
    for lat, lon in ((40.75, -73.99), (38.25, -85.76)):       # NYC (2-for-1 allowed to half price), Louisville
        assert O.drink_law(lat, lon, ["bogo", "percent_off"]) is None, (lat, lon)
    # (review of #52) Illinois (235 ILCS 5/6-28) and South Carolina (61-6-4550) bar 2-for-1, half price is not barred
    for lat, lon, st in ((41.88, -87.63, "IL"), (34.0, -81.03, "SC"), (39.96, -83.0, "OH"), (29.76, -95.37, "TX")):
        assert O.drink_law(lat, lon, ["bogo"])["state"] == st and not O.drink_law(lat, lon, ["percent_off"]), (lat, lon)
    assert O.drink_law(61.2156, -149.9256, []) is None
    # (review of #36) at the lines, 1:500k outlines: the 1:20M one put Seekonk MA (0.5 km from the line) in Rhode Island
    # (2026-11-20) Seekonk is in Massachusetts, now listed itself (204 CMR 4.03)
    for lat, lon, st in ((41.8084, -71.3370, "MA"), (41.8137, -71.3701, "RI"), (41.3712, -71.8420, None),
                         (41.3776, -71.8273, "RI"), (35.0074, -80.9451, "SC"), (35.0833, -80.8923, "NC"),
                         (38.2776, -85.7372, "IN"), (41.6156, -87.5295, "IL"), (41.5834, -87.5000, "IN"),
                         (40.7391, -114.0731, None), (40.7372, -114.0370, "UT"), (55.3422, -131.6461, "AK"),
                         (55.9381, -129.9881, None)):
        got = O.drink_law(lat, lon, ["bogo"])
        assert (got and got["state"]) == st or (got is None and st is None), (lat, lon, got)


def _chain_offer(i, title, brand, name, price, dist=600, serves="one", min_qty=None, dishes=None, gates=(), **kw):
    """A chain offer table row as the ranker reads it (chain_offers.as_deal): typed serves / min_qty."""
    return D(i, title, scope="brand", brand=brand, dist=dist, venue=brand, venue_extra={**_OPEN, "name": name},
             items=[{"name": title.lower(), "price": price}], price=price, serves=serves, min_qty=min_qty,
             tags={"basis": ["time_limited"], "gate": list(gates)}, **({"dishes": dishes} if dishes else {}), **_EVERY, **kw)


def test_s8_one_person_ask_group_offers_follow_labelled_and_lead_a_group_ask():
    """Blind s8 test: Pizza Hut's $21.99 two-pizza box and ten chili dogs led one person's dinner ask. A table row
    typed `serves: group` follows every one-person answer (the far ring's too), labelled; a group ask puts it first."""
    eve = datetime(2026, 11, 20, 18, 30, tzinfo=NY)
    box = _chain_offer(1, "Triple Treat Box: 2 medium pizzas, breadsticks from $21.99", "pizza hut", "Pizza Hut", 21.99,
                       dist=300, serves="group")
    pairs = _chain_offer(2, "Papa Pairings: two or more eligible items from $6.99 each", "papa johns", "Papa John's", 6.99,
                         dist=500, min_qty=2)
    combo = _chain_offer(3, "Dave's single combo for $7.99, limited time", "wendys", "Wendy's", 7.99, dist=1900)
    assert R.profile(box)["party"] and not R.profile(pairs)["party"] and R.profile(pairs)["min_qty"] == 2
    res = R.rank_find([box, pairs, combo], {"now": eve, "near_m": 1600, "intent": __import__(
        "dealfinder.atlas.intent", fromlist=["parse"]).parse("I'm hungry for dinner, show me the deals near me for dinner", eve)})
    got = [(d["deal_id"], d["label"]) for d in res["deals"]]
    assert [g[0] for g in got] == [pairs["deal_id"], combo["deal_id"], box["deal_id"]], got
    assert got[0][1].endswith("buy 2 or more") and got[2][1].endswith("for a group"), got
    grp = _find([box, pairs, combo], "family dinner deals for the family", eve)["deals"]
    assert grp[0]["deal_id"] == box["deal_id"], [d["title"] for d in grp]


def test_group_ask_puts_family_offers_and_local_ones_before_a_buy_several_code():
    """(2026-11-20, live) "family dinner deals" in Midtown led with Shake Shack's "order 2 Shackburgers, get 1 free"
    code (typed `serves: group`, a count of one dish) ahead of every local row. A group ask puts offers made for a
    table first (a family meal, a bundle, kids eat free), then everything else alike, so a place's own offer comes
    before a chain's buy-several code."""
    eve = datetime(2026, 11, 21, 18, 30, tzinfo=NY)
    shack = _chain_offer(1, "Order 2 single Shackburgers, get 1 free with code BOGOSHACK", "shake shack", "Shake Shack", None,
                         dist=100, serves="group", code="BOGOSHACK")
    feast = _chain_offer(2, "$29.99 family meal: 8 pc chicken with 3 large sides", "kfc", "KFC", 29.99, dist=900,
                         serves="group")
    # (2026-11-23) the place's own offer here is one the whole table can use; a one-person format (below) goes last
    local = D(3, "Half-price appetizers and $5 drafts, 5-10pm", dist=400, start_time="17:00", end_time="22:00",
              venue_extra=_OPEN)
    kids = D(4, "Kids eat free with each adult entree, Saturday", dist=700, start_time="16:00", end_time="21:00",
             venue_extra=_OPEN, days=[5])
    assert R.profile(feast)["family"] and R.profile(kids)["family"] and not R.profile(shack)["family"]
    got = [d["deal_id"] for d in _find([shack, feast, local, kids], "family dinner deals near me", eve)["deals"]]
    assert got.index(feast["deal_id"]) < got.index(local["deal_id"]) < got.index(shack["deal_id"]), got
    assert got.index(kids["deal_id"]) < got.index(local["deal_id"]), got
    # one person's ask: unchanged (a group offer follows every one-person answer)
    one = [d["deal_id"] for d in _find([shack, feast, local], "dinner deals near me", eve)["deals"]]
    assert one[0] == local["deal_id"], one


def test_panel53_group_ask_puts_one_person_formats_last_and_says_so():
    """(2026-11-23 panel baseline: group asks 17% correct) Domino's personal pizza, McDonald's meal deal and a lunch
    special led "dinner deals for a family of 4" and "lunch deals for 8 people" while a large pizza, a two-pizza box
    or a buy-several code was in the answer. A head count is a group ask; one person's format goes last; when only
    those are known, the sentence says so first."""
    from dealfinder.atlas import intent as I, search as S
    for q in ("dinner deal for 5 people near me", "lunch deals for 8 people near me", "pizza deal to feed 4 people near me",
              "restaurant deals for a group of 4 nearby", "dinner deals for a family of 4 near me", "party of 6 dinner"):
        assert I.parse(q, datetime(2026, 11, 24, 18, 0))["group"], q
    for q in ("cheap lunch for me", "lunch for one person", "dinner deals near me"):
        assert not I.parse(q, datetime(2026, 11, 24, 18, 0))["group"], q
    eve = datetime(2026, 11, 21, 18, 30, tzinfo=NY)
    personal = _chain_offer(1, "Personal Detroit-style parmesan crust pizza $5.99 each with your favorite topping",
                            "dominos", "Domino's", 5.99, dist=100)
    large = _chain_offer(2, "Weeklong carryout: large 1-topping pizza, 8-pc wings or boneless chicken $7.99 each",
                         "papa johns", "Papa John's", 7.99, dist=600)
    meal = _chain_offer(3, "From $5: McDouble or McChicken meal with 4-pc nuggets (lunch to late night)", "mcdonalds",
                        "McDonald's", 5.0, dist=50)
    assert R.single_serve(personal) and R.single_serve(meal) and not R.single_serve(large)
    assert not R.single_serve({"title": "Happy hour: half-price appetizers and $5 drafts"})
    assert not R.single_serve({"title": "$1 oysters"})
    got = [d["deal_id"] for d in _find([personal, large, meal], "dinner deals for a family of 4 near me", eve)["deals"]]
    assert got[0] == large["deal_id"], got
    one = [d["deal_id"] for d in _find([personal, large, meal], "dinner deals near me", eve)["deals"]]
    assert one[0] != large["deal_id"], one        # one person's ask: unchanged
    raws = {"a": meal}
    said = S.group_note("Dinner deals on then: From $5 ... at McDonald's (2 min walk). Also: 1 more on then.", [{"id": "a"}],
                        raws, {"group": True})
    assert said.startswith(S.GROUP_NOTE.format("group")), said
    assert S.group_note("x", [{"id": "a"}], {"a": large}, {"group": True}) == "x"
    assert S.group_note("x", [{"id": "a"}], raws, {"group": False}) == "x"
    # an offer made for a group further down (an everyday bundle, a third party's report) is named first, never "none"
    bundle = _chain_offer(4, "Grand papa pizza + 2-liter Pepsi bundle from $17.49, carryout", "papa johns", "Papa John's",
                          17.49, dist=1100)
    shaped_b = {"id": "b", "title": bundle["title"], "venue": {"name": "Papa John's", "distance_m": 1100},
                "label": "everyday price: from $17.49"}
    said = S.group_note("Only 3 combo deals known within 1.6 km; on then: Luxe Box at Taco Bell.", [{"id": "a"}, shaped_b],
                        {"a": meal, "b": bundle}, {"group": True}, [], "America/New_York")
    assert said.startswith("For a group: Grand papa pizza + 2-liter Pepsi bundle from $17.49") and \
        "One-person offers: only 3 combo deals" in said and S.GROUP_NOTE not in said, said


def test_review56_prices_and_couples_are_not_group_head_counts():
    """(review of #56, out-of-panel asks) A price or a count of items is not a head count ("2 for $6", "5 dollar
    lunch", "3 for $10"), and two people are a couple: their ask keeps one person's formats in order and is never told
    "these are one-person offers"."""
    from dealfinder.atlas import intent as I, search as S
    at = datetime(2026, 11, 24, 18, 0)
    for q in ("2 for $6 deal near me", "5 dollar lunch near me", "$5 meal deal around here", "3 for $10 deal",
              "2 tacos for $5", "6 wings for $5", "4 dollar breakfast nearby", "for 5 dollars", "12 inch pizza deal",
              "5 guys burger deal"):
        assert not I.parse(q, at)["group"], q
    for q in ("cheap dinner for 5 people near here", "party of 6 looking for a deal tonight", "where can 7 of us eat cheap",
              "deal for a table of 5 tonight", "need to feed 6 people cheap", "five of us", "feeds 4"):
        p = I.parse(q, at)
        assert p["group"] and not p["couple"], q
    for q in ("2 people deal", "two of us happy hour", "date night for 2", "dinner for two"):
        p = I.parse(q, at)
        assert p["group"] and p["couple"], q
    assert not I.parse("family dinner for two adults and kids", at)["couple"]
    meal = _chain_offer(3, "From $5: McDouble or McChicken meal with 4-pc nuggets (lunch to late night)", "mcdonalds",
                        "McDonald's", 5.0, dist=50)
    assert S.group_note("x", [{"id": "a"}], {"a": meal}, {"group": True, "couple": True}) == "x"


def test_s8_same_chain_rule_item_ask_takes_the_dish_meal_ask_the_cheapest_single_meal():
    """One chain, several offers for one need: McDonald's $5 McDouble meal before its $8 Quarter Pounder meal for a
    dinner ask; Taco Bell's value menu naming the burrito before its Luxe Box (a bundle holding it) for "burritos"."""
    eve = datetime(2026, 11, 20, 18, 30, tzinfo=NY)
    qpc = _chain_offer(1, "$8 Quarter Pounder with Cheese meal with medium fries and a drink", "mcdonalds", "McDonald's", 8.0)
    dbl = _chain_offer(2, "From $5: McDouble or McChicken meal with 4-pc nuggets (lunch to late night)", "mcdonalds",
                       "McDonald's", 5.0)
    got = _find([qpc, dbl], "I'm hungry for dinner, show me the deals near me for dinner", eve)["deals"]
    assert got[0]["deal_id"] == dbl["deal_id"], [d["title"] for d in got]
    assert R._title_dayparts(dbl["title"]) == ["lunch", "late_night", "dinner"]       # "lunch to late night" runs through dinner
    noon = datetime(2026, 11, 21, 12, 0, tzinfo=NY)
    box = _chain_offer(3, "Luxe Box $5 Classic, $7 Supreme, $9 Discovery", "taco bell", "Taco Bell", 5.0, dishes=["cravings box"])
    menu = D(4, "Luxe value menu: items from $1.39 to $2.99 each", scope="brand", brand="taco bell", dist=600, venue="taco bell",
             venue_extra={**_OPEN, "name": "Taco Bell"}, items=[{"name": "chili cheese burrito", "price": 2.99}],
             dishes=["burrito"], tags={"basis": ["standing_value_menu"]}, **_EVERY)
    got = _find([box, menu], "best deal on burritos near me", noon)["deals"]
    assert got and got[0]["deal_id"] == menu["deal_id"], [(d["title"], d["group"]) for d in got]


def test_s8_app_and_rewards_offers_say_so_in_every_mode():
    """Noodles & Company's rewards-only drink BOGO led best-mode drinks answers with no condition said."""
    eve = datetime(2026, 11, 22, 17, 0, tzinfo=NY)
    bogo = D(1, "Rewards members: buy a Coca-Cola freestyle drink, get one free on $15+ orders", scope="brand",
             brand="noodles and company", venue_extra={**_OPEN, "name": "Noodles & Company"},
             tags={"gate": ["loyalty", "min_spend"], "category": ["drinks"]}, **_EVERY)
    from dealfinder.atlas import intent as I
    res = R.rank_all([bogo], {"now": eve, "intent": I.parse("where can I get a cheap drink?", eve)})
    rows = res["deals"] + res["chains"]
    assert rows and all(x["needs"] == "a rewards account" for x in rows), [(x["title"], x.get("needs")) for x in rows]


# ------------------------------------------------------------------ panel v1 serving faults (2026-11-21)

def test_panel_v1_local_party_offer_is_typed_by_the_one_rule_and_follows_one_persons_answer():
    """Giovannie's "cheese pizza, 6 garlic knots & 2-liter soda" and La Roma's "50 pc wings ... for $75 each" led one
    person's dinner asks: only chain table rows carried `serves`. Every row is now typed by chain_offers.serves_of, in
    both rankers, and `_for_group` is the one flag the answer reads."""
    eve = datetime(2026, 11, 23, 18, 30, tzinfo=NY)
    late = {"start_time": "10:30", "end_time": "23:59"}
    bundle = D(1, "Cheese pizza, 6 garlic knots & 2-liter soda $22.95", dist=200, venue_extra=_OPEN, price=22.95,
               tags={"basis": ["bundle_price"]}, **late)
    platter = D(2, "Lover deals: 50 pc wings, 30 pc tenders or 10 pc sliders for $75 each", dist=250, venue_extra=_OPEN,
                price=75.0, tags={"basis": ["special_price"]}, **late)
    one = D(3, "Monday half-price wings and tenders", dist=600, venue_extra=_OPEN, tags={"basis": ["percent_off"]}, **late)
    for x in (bundle, platter):
        assert R.profile(x)["party"] and not R.profile(x)["party_links"], x["title"]
    assert not R.profile(one)["party"]
    got = _find([bundle, platter, one], "any dinner specials around here right now?", eve)["deals"]
    assert got and got[0]["deal_id"] == one["deal_id"], [d["title"] for d in got]
    assert all(d["_for_group"] for d in got[1:]) and not got[0]["_for_group"]
    assert all("for a group" in d["label"] for d in got[1:]), [d["label"] for d in got]
    # a group ask wants them, and they are not flagged
    grp = _find([bundle, platter, one], "dinner deals for the family", eve)["deals"]
    assert grp and not any(d["_for_group"] for d in grp) and grp[0]["deal_id"] != one["deal_id"], [d["title"] for d in grp]
    # best mode (drinks, late night): an offer for a group follows a one-person row of its tier
    from dealfinder.atlas import intent as I
    night = datetime(2026, 11, 20, 23, 30, tzinfo=NY)
    bucket = D(4, "6 pieces signature chicken or tenders for $10", dist=300, venue_extra=_OPEN, price=10.0,
               tags={"basis": ["time_limited"]}, **_EVERY)
    fries = D(5, "$5 loaded fries late night", dist=700, venue_extra=_OPEN, price=5.0, tags={"basis": ["special_price"]},
              **_EVERY)
    res = R.rank_all([bucket, fries], {"now": night, "intent": I.parse("", night)})
    rows = res["deals"] + res["chains"]
    assert R.profile(bucket)["party"] and len(rows) == 2 and len({x["rank_tier"] for x in rows}) == 1, \
        [(x["title"], x["rank_tier"]) for x in rows]
    assert rows[0]["deal_id"] == fries["deal_id"] and rows[1]["why"].get("below") == "offers for one person", \
        [(x["title"], x["why"].get("below")) for x in rows]


def test_panel_v1_a_condition_does_not_override_the_days():
    """Mike's at Venetia's bloody mary "during 1pm Sunday games" (Sun 12:30-4pm) led a Saturday cocktail ask as
    "only during 1pm Sunday games". On another day it is another day's row, its condition said and still gated."""
    sat = datetime(2026, 11, 21, 17, 30, tzinfo=NY)
    bm = D(1, "$10 Tito's bloody mary during 1pm Sunday games", days=[6], start_time="12:30", end_time="16:00",
           venue_extra=_OPEN, price=10.0, tags={"basis": ["special_price"], "gate": ["conditional"]})
    from dealfinder.atlas import intent as I
    res = R.rank_all([bm], {"now": sat, "intent": I.parse("cocktail happy hour nearby", sat)})
    assert not any(d.get("at_status") in ("on_now", "starts_soon", "conditional") for d in res["deals"] + res["chains"])
    x = R._score_row(bm, sat, sat, I.parse("cocktail happy hour nearby", sat), set(), (), {}, set(), set(), {}, {}, set(), sat)
    assert x["at_status"] == "other_day" and x["rank_tier"] == R.TIER_OTHER_DAY, (x["at_status"], x["rank_tier"])
    assert "Sunday games" in x["when"]["text"] and x["when"]["condition"] and x["_gated"], x["when"]
    sun = datetime(2026, 11, 22, 13, 0, tzinfo=NY)
    y = R._score_row(bm, sun, sun, {}, set(), (), {}, set(), set(), {}, {}, set(), sun)
    assert y["at_status"] == "conditional" and y["rank_tier"] == R.TIER_CONDITIONAL, (y["at_status"], y["rank_tier"])


def test_panel_v1_a_meal_the_title_names_is_the_deals_meal():
    """Paris Bar (a bar, no stored hours) "$32 weekday lunch prix fixe", no hours, led a 7pm dinner ask: "prix fixe"
    counted as dinner words, and the bar's assumed evening hours stood in for its lunch."""
    from dealfinder.atlas import intent as I
    thu7 = datetime(2026, 12, 3, 19, 0, tzinfo=NY)
    pf = D(1, "$32 weekday lunch prix fixe: one starter, one main and one dessert", days=[0, 1, 2, 3, 4],
           venue_extra={"amenity": "bar", "name": "Paris Bar"}, price=32.0, tags={"basis": ["lunch_special"]}, **_EVERY)
    assert not R.daypart_match(pf, ["dinner"], thu7.date()) and R.daypart_match(pf, ["lunch"], thu7.date())
    assert R.time_status(pf, pf["venue"], thu7)["status"] not in ("on_now", "starts_soon")
    assert R.time_status(pf, pf["venue"], thu7.replace(hour=12, minute=30))["status"] == "on_now"
    got = _find([pf], "restaurant deals near me for dinner", thu7)["deals"]
    assert not any(d["group"] == "match_now" for d in got), [(d["title"], d["group"]) for d in got]
    # a prix fixe that names no meal is still a dinner deal, and a dinner title keeps its own meal
    for t in ("$45 prix fixe, three courses", "$29.95 prix-fixe dinner per guest"):
        x = D(2, t, days=[3], venue_extra={"amenity": "restaurant"}, price=40.0, **_EVERY)
        assert R.daypart_match(x, ["dinner"], thu7.date()), t


def test_panel_v1_the_newest_read_of_an_offer_decides_its_days():
    """The Gin Mill's "Fry Day: $5 fries" read as Saturday on Nov 10 was read again from the same menu page as Friday
    on Nov 17; the Saturday copy led a Saturday dinner ask. Two rows read together (two nights) both stand."""
    page = [{"url": "https://www.theginmillnyc.com/menus/", "kind": "venue_site"}]
    old = D(1, "Fry Day: $5 fries", venue="gm", days=[5], price=5.0, evidence=page, **_EVERY,
            last_checked=datetime(2026, 11, 10, 7, 41, tzinfo=NY).isoformat())
    new = D(2, "$5 fries on Friday (Fry Day)", venue="gm", days=[4], price=5.0, evidence=page, **_EVERY,
            last_checked=datetime(2026, 11, 17, 19, 0, tzinfo=NY).isoformat())
    assert R._superseded([old, new]) == {old["deal_id"]}
    same_day = dict(old, last_checked=new["last_checked"])
    assert R._superseded([same_day, new]) == set(), "read together: two nights of one special"
    other_page = dict(old, evidence=[{"url": "https://www.theginmillnyc.com/events/"}])
    assert R._superseded([other_page, new]) == set()
    other_price = dict(old, price=6.0)
    assert R._superseded([other_price, new]) == set()


def test_panel_v1_a_meal_said_only_as_when_one_dish_is_served_is_a_menu_price():
    """Westville's "Weekday lunch: market vegetables $9" and Mominette's "$9 mixed greens salad at dinner" led lunch and
    dinner asks as deals: no saving, no offer word, the meal only says when the dish is served."""
    for t in ("$9 mixed greens salad at dinner", "Weekday lunch: market vegetables $9",
              "Weekday lunch: market vegetables $9, Mon-Fri 11:30am-4pm"):    # (the stored title carries its window)
        x = D(1, t, tags={"basis": ["time_limited", "special_price"]}, price=9.0)
        assert R.meal_hours_only(x) and R.menu_price_of(x), t
    for t in ("Lunch: 2 tacos and a soda $9", "$29 weekday lunch prix fixe", "Weekday lunch: $12 burger special",
              "Dinner: half off pasta", "Lunch: $15 salad, sandwich or soup", "$12 lunch", "Happy hour $5 fries at dinner"):
        x = D(2, t, tags={"basis": ["time_limited", "special_price"]})
        assert not R.meal_hours_only(x) and not R.menu_price_of(x), t
    reg = D(3, "$9 mixed greens salad at dinner", tags={"basis": ["time_limited"]},
            items=[{"name": "mixed greens salad", "price": 9.0, "regular_price": 14.0}])
    assert not R.meal_hours_only(reg), "a regular price beside it is a discount"
    from dealfinder.atlas import intent as I
    noon = datetime(2026, 12, 3, 12, 30, tzinfo=NY)
    veg = D(4, "Weekday lunch: market vegetables $9, Mon-Fri 11:30am-4pm", days=[0, 1, 2, 3, 4], start_time="11:30",
            end_time="16:00", venue_extra=_OPEN, price=9.0, tags={"basis": ["time_limited", "special_price", "lunch_special"]})
    combo = D(5, "Lunch combo: pasta, sauce and a soda for $13.90", days=[0, 1, 2, 3, 4], start_time="12:00",
              end_time="15:00", venue_extra=_OPEN, price=13.9, tags={"basis": ["bundle_price", "time_limited"]})
    got = R.rank_find([veg, combo], {"now": noon, "intent": I.parse("best lunch deal near me", noon)})["deals"]
    assert [d["deal_id"] for d in got] == [combo["deal_id"]], [d["title"] for d in got]


def test_panel_v1_a_chain_offer_sits_at_an_attested_branch():
    """Wendy's offer was served at 551 Boylston St, Boston, a bare OSM point (no page, no hours) that Wendy's own
    locator does not list. An attested branch (its locator page or opening hours on the map) within 1.6 km wins."""
    bare = {"venue_id": "node/1", "name": "Wendy's", "branch_of": "wendys", "brand_key": "wendys", "distance_m": 617}
    real = {"venue_id": "node/2", "name": "Wendy's", "branch_of": "wendys", "brand_key": "wendys", "distance_m": 1194,
            "website": "https://locations.wendys.com/united-states/ma/boston/157-a-massachusetts-avenue"}
    far = dict(real, venue_id="node/3", distance_m=2300)
    assert not R.branch_attested(bare) and R.branch_attested(real)
    assert R.branch_attested({"opening_hours": "Mo-Su 10:00-22:00"})
    assert R.branch_pick([bare, real])["venue_id"] == "node/2"
    assert R.branch_pick([bare, far])["venue_id"] == "node/1", "beyond the circle the nearest still stands"
    assert R.branch_pick([real, bare])["venue_id"] == "node/2" and R.branch_pick([]) is None
    offer = {"deal_id": "w1", "scope": "brand", "brand_key": "wendys", "title": "$7.99 Dave's single combo"}
    got = R.attach_brand_deals([offer], [bare, real])
    assert got and got[0]["venue"]["venue_id"] == "node/2", got


def test_review45_untyped_rows_read_who_it_feeds_from_the_title():
    """(review of #45) A local row is typed from its title alone: its summary is the reader's paraphrase ("six burgers
    are $8 each" for "$8 burgers"). A title that prices three or more things is a list of specials."""
    burgers = D(1, "$8 burgers on Wednesdays, 4pm-12am", price=8.0,
                summary="On Wednesday nights from 4pm to 12am, six burgers are $8 each: classic, smokehouse, deviled")
    hh = D(2, "Happy hour: $6 beer, $10 wine, $12 specialty cocktails, snacks to share", price=6.0)
    for x in (burgers, hh):
        assert not R.profile(x)["party"], x["title"]
    assert R.profile(D(3, "Mon-Thu special: cheese pizza, 6 garlic knots & 2-liter soda $22.95"))["party"]
    # a typed chain row keeps its table's reading
    assert R.profile(D(4, "$8 burgers", serves="group"))["party"]


def test_review45_a_drink_or_two_dishes_at_a_meal_stay_specials():
    """(review of #45) The widened menu-price rule first dropped brunch drink specials and two-dish lunch specials."""
    for t in ("Weekend brunch: $25 bottomless mimosas, 10am-3pm Saturday and Sunday", "Sundays: $9 mimosas at brunch",
              "Sunday brunch 11am-4pm: $5 H-Town drafts", "Lunch 12-3pm: rump steak $22 or schnitzel $20",
              "Sunday lunch 12-3pm: margherita or pepperoni pizza $15 each"):
        assert not R.meal_hours_only(D(1, t, price=9.0)), t
    for t in ("$8 seasonal fruit salad at breakfast", "$5.25 simple salad at lunch, Wed-Fri 11:30am-1:30pm"):
        assert R.meal_hours_only(D(2, t, price=8.0)), t


def test_review45_a_page_read_in_parts_is_one_schedule_not_two_versions():
    """(review of #45) Maggie Reilly's specials page was read as Mon/Wed/Fri rows on Nov 10 and Tue/Thu/Sat rows on
    Nov 20; the newest-read rule dropped the first three. A read that wrote the offer on several days is a part of a
    schedule; an unpriced offer is never a version."""
    page = [{"url": "https://maggiereillys.com/specials", "kind": "venue_site"}]
    nov10 = datetime(2026, 11, 10, 21, 9, tzinfo=NY).isoformat()
    nov20 = datetime(2026, 11, 20, 1, 25, tzinfo=NY).isoformat()
    old = [D(i, f"{n} happy hour: $6 house lager, house shots or PBR; $8 mixed drinks", venue="mr", days=[d], price=6.0,
             evidence=page, last_checked=nov10, **_EVERY) for i, (n, d) in enumerate((("Monday", 0), ("Wednesday", 2),
                                                                                       ("Friday", 4)), 1)]
    new = [D(i, f"{n} happy hour: $6 house lager, house shots or PBR; $8 mixed drinks", venue="mr", days=[d], price=6.0,
             evidence=page, last_checked=nov20, **_EVERY) for i, (n, d) in enumerate((("Tuesday", 1), ("Thursday", 3),
                                                                                       ("Saturday", 5)), 4)]
    assert R._superseded(old + new) == set()
    unpriced = [dict(old[0], price=None), dict(new[0], price=None)]
    assert R._superseded(unpriced) == set()


def test_review45_an_attested_branch_is_preferred_only_within_a_ten_minute_walk_more():
    """(review of #45) A bare map point is often a real store: the attested branch wins only when it is at most
    ATTESTED_EXTRA_M farther (the panel's McDonald's at 461 m was real; its attested branch at 1.3 km is not taken)."""
    bare = {"venue_id": "node/1", "name": "McDonald's", "branch_of": "mcdonalds", "distance_m": 461}
    far = {"venue_id": "node/2", "name": "McDonald's", "branch_of": "mcdonalds", "distance_m": 1316,
           "opening_hours": "24/7"}
    assert R.branch_pick([bare, far])["venue_id"] == "node/1"
    assert R.branch_pick([dict(bare, distance_m=617), dict(far, distance_m=1194)])["venue_id"] == "node/2"


def test_dish_tie_is_the_same_under_any_hash_seed():
    """(2026-12-09) dish_fit picked among dishes at the same distance from the ask in the link set's hash order, so the
    matched item ("cheeseburger slider" or "fried chicken slider" for "burger") changed between server processes
    (PYTHONHASHSEED): 2 of 309 answers on the perf digest. The tie now goes to the first dish id. Run in fresh
    processes under several seeds: every one gives the same answers."""
    import subprocess
    code = ("import json, sys; sys.path.insert(0, %r)\n"
            "from dealfinder.atlas import rank as R\n"
            "cases = [(['cheeseburger', 'slider'], 'burger'), (['slider', 'cheeseburger'], 'burger'),"
            " (['taquito', 'birria_taco', 'fish_taco', 'street_taco'], 'taco'), (['ipa', 'lager', 'stout'], 'beer'),"
            " (['margarita', 'mojito', 'martini'], 'cocktail')]\n"
            "print(json.dumps([R.dish_fit({'deal_id': str(i), 'dishes': d}, a) for i, (d, a) in enumerate(cases)]))"
            % str(Path(__file__).resolve().parents[2]))
    outs = set()
    for seed in range(8):
        r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=120,
                           env={**os.environ, "PYTHONHASHSEED": str(seed)})
        assert r.returncode == 0, r.stderr[-2000:]
        outs.add(r.stdout.strip())
    assert len(outs) == 1, outs
    got = json.loads(outs.pop())
    assert got[0][1] == got[1][1] == "cheeseburger", got

def test_perf_same_index_answers_as_the_full_scan():
    """(perf, 2026-12-09) rank_all's one-row-per-business / one-row-per-offer checks read an index of the rows placed
    so far instead of scanning them all: on random rows (shared names, prefixes, generic names, rows a few metres to
    a few km apart, missing and NaN coordinates, high latitudes) every answer equals the plain scan's."""
    import random
    rnd = random.Random(7)
    names = ["the whiskey", "the whiskey brooklyn", "crave fishbar", "crave sushi bar", "the bar", "the bar grill",
             "eureka", "eureka austin", "fools gold", "fools gold nyc", "joe's pizza", "joes pizza", "", "tacos el gordo",
             "the bar room", "landshark bar grill", "5 o'clock somewhere"]
    titles = ["$5 beers and $6 wines", "$5 beer and $6 wine", "half price oysters", "half-price oysters daily",
              "$1 tacos tuesday", "taco tuesday $1 tacos", "", "2 for 1 margaritas", "$6 burger"]

    def row(i):
        la0, lo0 = rnd.choice([(40.7483, -73.9499), (64.84, -147.72), (32.71, -117.16)])
        r = rnd.random()
        la = None if r < 0.05 else (float("nan") if r < 0.07 else la0 + rnd.uniform(-1, 1) * rnd.choice([0.0003, 0.002, 0.03]))
        lo = None if 0.07 <= r < 0.1 else lo0 + rnd.uniform(-1, 1) * rnd.choice([0.0003, 0.002, 0.03])
        d = {"deal_id": f"d{i}", "title": rnd.choice(titles), "_vid": f"v{rnd.randrange(30)}"}
        d["_biz"] = R._biz({"name": rnd.choice(names), "lat": la, "lon": lo})
        d["_otoks"] = R._offer_tokens(d)
        return d

    checked = [0]
    for trial in range(40):
        placed, idx = [], R._SameIndex()
        for i in range(120):
            x = row(i)
            try:                 # (a text coordinate makes the scan itself raise: nothing to compare)
                want_b = any(R.same_business(x["_biz"], y["_biz"]) for y in placed)
                want_o = any(R.same_offer(x, y) for y in placed)
                want_f = any(R.same_offer(x, y) for y in placed if y["_vid"] != x["_vid"])
            except TypeError:
                want_b = None
            if want_b is not None:
                assert idx.any_business(x["_biz"]) == want_b, (trial, i, x["_biz"])
                got_o, got_f = idx.any_offer(x), idx.any_offer(x, other_venues=True)
                if got_o is not None:        # None: x's own coordinates are odd, the caller scans
                    assert got_o == want_o, (trial, i, x)
                    assert got_f == want_f, (trial, i, x)
                    checked[0] += 1
            if rnd.random() < 0.5:
                placed.append(x)
                idx.add(x)
    assert checked[0] > 3000, checked



def test_wedge_happy_hour_ask_wants_a_happy_hour():
    """(2026-12-15, NYC wedge eval) all-day pizza, a hero BOGO, a luncheon special and 20% off a cafe's menu answered
    "happy hour" because their hours overlap 2-7pm; both blind readers judged them no answer. A happy-hour ask now
    takes a happy hour by name, anything with alcohol, any offer at a bar, or a food offer boxed into 2-9pm."""
    hh = {"dayparts": ["happy_hour"], "daypart_source": "text"}
    tue = datetime(2026, 12, 15, 15, 35, tzinfo=NY)
    m = lambda d: R.match_detail(d, hh, tue)["matched"]  # noqa: E731
    rest = {"amenity": "restaurant"}
    assert not m(D(1, "$12.50 medium cheese pizza", venue_extra=rest, start_time="11:30", end_time="22:30"))
    assert not m(D(2, "Buy 1 hero, get the second half off ($16.50)", venue_extra={"amenity": "fast_food"},
                   start_time="11:00", end_time="21:00"))
    assert not m(D(3, "Luncheon special: entrees $11.95-$12.95 with rice and choice of soup or soda",
                   venue_extra=rest, start_time="11:30", end_time="16:00"))
    assert not m(D(4, "20% off your entire menu order", venue_extra={"amenity": "cafe"}, start_time="13:00",
                   end_time="18:00"))
    assert not m(D(5, "4 tacos for $15", venue_extra=rest, start_time=None, end_time=None))
    # still a happy-hour answer
    assert m(D(6, "Happy hour: $10 bites", venue_extra=rest, start_time="15:00", end_time="18:00"))
    assert m(D(7, "$8 frozen margaritas", venue_extra=rest, start_time="13:00", end_time="18:00"))
    assert m(D(8, "$1 oysters", venue_extra=rest, start_time="16:00", end_time="19:00"))
    assert m(D(9, "$10 burger and fries", venue_extra={"amenity": "pub"}, start_time="12:00", end_time="22:00"))
    assert m(D(10, "Half-price appetizers and drink specials", venue_extra=rest, start_time=None, end_time=None,
               deal_type="happy_hour"))
    assert m(D(11, "Pasta and wine night: pasta $15, half price glasses of wine", venue_extra=rest,
               start_time="16:00", end_time="22:00"))
    # a lunch or dinner ask is unchanged by this
    assert R.match_detail(D(1, "$12.50 medium cheese pizza", venue_extra=rest, start_time="11:30", end_time="22:30"),
                          {"dayparts": ["lunch"], "daypart_source": "text"}, tue.replace(hour=12))["matched"]


# ------------------------------------------------------------------ chain fill in sparse areas (2026-12-20)

def test_chain_fill_best_mode_sparse_area_fills_to_ten_one_row_per_chain():
    """the owner, 2026-12-20: "Definitely show chain deals." Broken Arrow, OK served 5 rows while Taco Bell's Luxe Box (9 min
    walk) and Sonic's $7 meal were held back by THE chain rule's cap of 2. In a sparse area (ctx area_locals under
    CHAIN_FILL_LOCALS) chain rows on at the asked time fill the slots the locals leave, up to CHAIN_FILL_TO rows, one
    per chain; locals keep their places. Rows that need the app or a rewards account, third-party reports and a
    chain's second offer never take a fill slot."""
    chains = [CH(100 + i, f"$5 meal deal {i}", f"chain{i}", dist=300 + 50 * i) for i in range(10)]
    chains.append(CH(120, "$4 drafts in the app", "appchain", dist=150, tags={"gate": ["app"]}))
    chains.append(CH(121, "Half off wings for rewards members", "loyalchain", dist=160, tags={"gate": ["loyalty"]}))
    chains.append(CH(122, "$3 tacos", "thirdchain", dist=170, trust="reported", tags={"origin": ["third_party"]}))
    chains.append(CH(123, "$6 combo", "chain0", dist=180))                   # chain0's second offer
    local = [D(i, "$5 drafts and $3 tacos", dist=700 + i) for i in range(1, 4)]
    sparse = R.rank_all(chains + local, {**CTX, "area_locals": 12})
    rows = sparse["deals"]
    keys = [R.chain_key(d) for d in rows if R.chain_key(d)]
    assert len(rows) == R.CHAIN_FILL_TO == 10, [d["title"] for d in rows]
    assert sum(1 for d in rows if not R.chain_key(d)) == 3, "every local row stays"
    assert len(keys) == 7 and len(set(keys)) == 7, ("one row per chain", keys)
    # an app or rewards offer may hold one of THE chain rule's own two slots, labelled, as before; never a fill slot
    assert "thirdchain" not in keys and not any(d["why"].get("chain_fill") and d.get("needs") for d in rows), keys
    assert sum(1 for d in rows if d.get("needs")) <= R.CHAINS_IN_FIRST
    assert [bool(R.chain_key(d)) for d in rows[:3]] == [False] * 3, "the locals lead"
    assert all(rows[i]["score"] >= rows[i + 1]["score"] for i in range(len(rows) - 1)
               if rows[i]["rank_tier"] == rows[i + 1]["rank_tier"]), "scores never rise inside a tier"
    assert sum(1 for d in rows if d["why"].get("chain_fill")) == 7 - R.CHAINS_IN_FIRST
    # the same rows where locals are plentiful (no area count, or one at or over CHAIN_FILL_LOCALS): as before
    for ctx in (CTX, {**CTX, "area_locals": R.CHAIN_FILL_LOCALS}):
        r = R.rank_all(chains + local, ctx)
        assert sum(1 for d in r["deals"] + r["chains"] if R.chain_key(d)) == R.CHAIN_ROWS_MAX, \
            [d["title"] for d in r["deals"] + r["chains"]]
        assert len(r["deals"]) == 5
    # a full page of locals: no fill at all, even in a sparse area
    many = [D(10 + i, "$5 drafts and $3 tacos", dist=200 + 10 * i) for i in range(10)]
    r = R.rank_all(chains + many, {**CTX, "area_locals": 12})
    assert sum(1 for d in r["deals"] + r["chains"] if R.chain_key(d)) <= R.CHAIN_ROWS_MAX
    # later pages are not filled (paging serves everything in order already)
    assert R.chain_room({"area_locals": 12, "paging": True}, 0) == 0 and R.chain_room({"area_locals": 12}, 3) == 7
    assert R.chain_room({}, 0) == 0 and R.chain_room({"area_locals": 12}, 12) == 0


def test_chain_fill_best_mode_only_rows_on_then_that_answer_the_ask():
    """Fill rows answer the ask at the asked time: a chain offer that starts later today, or one that does not match
    a drinks ask, is not padding, even with room left."""
    on = [CH(200 + i, f"$5 drafts and $6 margaritas {i}", f"bar{i}", dist=300 + 40 * i) for i in range(4)]
    later = [D(210 + i, f"$5 drafts {i}", scope="brand", brand=f"late{i}", brand_key=f"late{i}", dist=250,
               start_time="21:00", end_time="23:00") for i in range(3)]
    food = [CH(220 + i, f"$5 burger meal {i}", f"burger{i}", dist=200) for i in range(3)]
    local = [D(1, "$4 drafts", dist=600)]
    r = R.rank_all(on + later + food + local, {**CTX, "area_locals": 5, "intent": {"categories": ["drinks"]}})
    keys = {R.chain_key(d) for d in r["deals"] if R.chain_key(d)}
    assert keys == {f"bar{i}" for i in range(4)}, keys
    assert not any(d["rank_tier"] not in R.ON_TIERS and R.chain_key(d) for d in r["deals"])


def test_chain_fill_find_mode_sparse_fills_dense_keeps_the_cap():
    """Find mode: a lunch ask in a sparse area with one local lunch special gets the chain lunch offers on then, one
    per chain, up to CHAIN_FILL_TO rows in all; an app-only offer, a later-today one and a group bundle stay out of
    the fill. Where locals are plentiful the cap of CHAIN_ROWS_MAX holds (the Jersey City rule)."""
    from dealfinder.atlas import intent as I
    now = datetime(2026, 11, 10, 12, 30, tzinfo=NY)
    q = I.parse("lunch", now)
    on = {"start_time": "11:00", "end_time": "16:00"}
    names = ["Wendys", "Sonic", "Arbys", "Zaxbys", "Tacobell", "Subway", "Dennys", "Ihop", "Kfc", "Popeyes", "Culvers"]
    rows = [D(10 + i, f"$6 lunch combo at {n}", scope="brand", brand=n.lower(), dist=200 + 100 * i,
              venue_extra={"name": n}, **on) for i, n in enumerate(names)]
    rows += [D(40, "$5 lunch combo in the app", scope="brand", brand="appco", dist=150, venue_extra={"name": "Appco"},
               tags={"gate": ["app"]}, **on),
             D(41, "$6 lunch combo at Laterco", scope="brand", brand="laterco", dist=160,
               venue_extra={"name": "Laterco"},
               start_time="17:00", end_time="20:00"),
             D(42, "Lunch party pack: 20 wings and 4 sides for $39.99", scope="brand", brand="packco", dist=170,
               venue_extra={"name": "Packco"}, **on),
             D(43, "$7 lunch combo at Wendys", scope="brand", brand="wendys", dist=900, venue_extra={"name": "Wendys"},
               **on)]
    local = D(5, "$9 lunch special: sandwich and soup", dist=900, **on)
    res = R.rank_find(rows + [local], {"now": now, "intent": q, "near_m": 1600, "area_locals": 8})
    got = res["deals"]
    keys = [R.chain_key(d) for d in got if R.chain_key(d)]
    assert len(got) == R.CHAIN_FILL_TO and len(keys) == 9 and len(set(keys)) == 9, [d["title"] for d in got]
    assert any(not R.chain_key(d) for d in got), "the local lunch special stays"
    assert not {"appco", "laterco", "packco"} & set(keys), keys
    assert keys[:3] == ["wendys", "sonic", "arbys"], ("nearest first", keys)
    # dense: the same rows, the cap holds
    res = R.rank_find(rows + [local], {"now": now, "intent": q, "near_m": 1600, "area_locals": 400})
    assert len(res["deals"]) == R.CHAIN_FILL_TO, "(2026-12-22) an ask that names a time is filled there too"
    untimed = {**q, "daypart_source": "clock"}
    for ctx in ({"now": now, "intent": q, "near_m": 1600},
                {"now": now, "intent": untimed, "near_m": 1600, "area_locals": 400}):
        res = R.rank_find(rows + [local], ctx)
        assert sum(1 for d in res["deals"] if R.chain_key(d)) == R.CHAIN_ROWS_MAX, [d["title"] for d in res["deals"]]
    # the Jersey City sandwich fixture with a dense area count is unchanged
    jq = datetime(2026, 11, 21, 12, 15, tzinfo=NY)
    jres = R.rank_find(_jc_sandwich_rows(), {"now": jq, "ref_now": jq, "near_m": 1600, "area_locals": 600,
                                             "intent": I.parse("best deal on sandwiches near me", jq)})
    assert sum(1 for d in jres["deals"] if R.chain_key(d)) == R.CHAIN_ROWS_MAX


def test_chain_rows_fill_up_after_the_local_ones():
    """(2026-12-26, owner) a local row within reach stands above every chain row it answers the ask as closely as."""
    row = lambda i, m=900, key=0, **k: {"id": i, "_dist": m, "_ask_key": key, "scope": "venue", **k}  # noqa: E731
    chain = lambda i, key=0: row(i, 200, key, scope="brand", brand="dominos")  # noqa: E731
    ids = lambda *rows: [x["id"] for x in R.locals_first(list(rows), 5000)]  # noqa: E731
    assert ids(row(1), chain(2), chain(3), row(4, 4900), row(5, 5100), row(6)) == [1, 4, 6, 2, 3, 5]
    assert ids(chain(1), chain(2, 2), row(3, key=1), row(4, key=3)) == [1, 3, 2, 4]            # fits less than the first, more than the second
    # how far one goes here: to the hundredth local deal, whatever it is for; the circle where fewer are known
    near = [D(i, "$5 taco", dist=10 * i) for i in range(1, 151)]
    assert R.reach_m(near, 500, 8000) == 1000 and R.reach_m(near, 1600, 8000) == 1600 and R.reach_m(near[:99], 1600, 8000) == 8000


def test_near_first_and_the_holiday_warning():
    """(2026-12-25) no row over ten miles above a nearer usable one; on a holiday every deal not made for the day carries
    the doubt, a chain's too, and only one that leaves holidays out loses its place."""
    row = lambda i, m, **k: {"id": i, "_dist": m, "at_status": "on_now", "rank_tier": R.TIER_NOW, **k}  # noqa: E731
    got = R.near_first([row(1, 27000), row(2, 600), row(3, 30000), row(4, 11000), row(5, 28000),
                        row(6, 500, at_status="other_day")])
    assert [x["id"] for x in got] == [2, 4, 1, 3, 5, 6]
    for rows in ([row(1, 27000), row(2, 500, at_status="other_day")], [row(1, 600), row(2, 27000)], []):
        assert R.near_first(rows) == rows
    nyd = datetime(2027, 1, 1).date()
    for d in ({"title": "$5 wells", "days": [4]}, {"title": "$6.99 meal", "scope": "brand"}):
        assert R.holiday_doubt(d, nyd) == "New Year's Day", d
        at_ = R.time_status(d, {}, datetime(2027, 1, 1, 18))
        assert at_["holiday"] and at_["status"] != "unconfirmed", at_
    assert R.holiday_doubt({"title": "Free hot dogs on New Year\u2019s Day"}, nyd) is None
    d = {"title": "$5 wells", "days": [4], "start_time": "16:00", "end_time": "19:00"}
    assert R.time_status({**d, "title": "$5 wells, except holidays"}, {}, datetime(2027, 1, 1, 18))["status"] == "unconfirmed"
    for t in ("$5 wells, not available on New Year's Day", "$5 wells. Closed New Year's Day", "$5 wells. CLOSED NEW YEAR\u2019S DAY"):
        assert R.time_status({**d, "title": t}, {}, datetime(2027, 1, 1, 18)) is None, t      # a wrong deal that day
        assert R.time_status({**d, "title": t}, {}, datetime(2027, 1, 8, 18))["status"] == "on_now", t
    # hidden on the day itself only, not on the days before, each holiday it names on its own
    week = {**d, "days": [0, 1, 2, 3, 4, 5, 6], "title": "$5 wells every day. Closed New Year's Day"}
    on = lambda x, *ymd: R.time_status(x, {}, datetime(*ymd, 18))  # noqa: E731
    assert on(week, 2027, 1, 1) is None and all(on(week, *x) for x in ((2026, 12, 29), (2026, 12, 30), (2026, 12, 31), (2027, 1, 2)))
    both = {**week, "title": "$5 wells every day. Closed New Year's Eve and New Year's Day"}
    assert on(both, 2026, 12, 31) is None and on(both, 2027, 1, 1) is None and on(both, 2026, 12, 30)
    # (review of #557) the store's own words: lists of days left out, unsure ones that keep the warning, days it does run
    eve = datetime(2026, 12, 31).date()
    for t in ("(Not offered on Valentine's Day, Easter, Mother's Day, Father's Day, Thanksgiving, Christmas Eve, New Year's Eve)",
              "the page excludes Halloween, St. Patrick's Day and New Year's Eve.",
              "not on Tuesdays (closed) or holidays such as Mother's Day, Easter, New Year's Eve, Valentine's Day",
              "not valid for private dining or on listed holidays (Christmas Eve & Day, New Year's Eve & Day)",
              "not served Sundays or on listed holidays (excluding p. holidays, christmas eve & new years eve)",
              "except holidays; no happy hour on Christmas Eve, Christmas Day, New Year's Eve and other listed holidays",
              "every day except Valentine's Day, Mother's Day, Father's Day and New Year's Eve, with food"):
        assert R.holiday_said(t, eve) is False, t
    for t in ("If you're not cooking on New Year's Eve, family meal $60", "Not to be missed: New Year's Eve buffet $40",
              "$75 prix fixe (excluding tax), New Year's Eve dinner", "Closed Monday, New Year's Eve buffet $30",
              "New Year's Eve closed early at 8pm", "Closed Christmas Day. New Year's Eve dinner $65",
              "Closed Christmas Eve, Christmas Day. New Year's Eve: half price champagne",
              "Not valid Christmas Eve. New Year's Eve $5 champagne", "Excludes Christmas. New Year's Eve and New Year's Day $5 mimosas",
              "Closed Christmas Day, New Year's Eve dinner $65", "Closed Christmas (New Year's Eve special: $5 wells)",
              "We are not closed New Year's Eve, $5 wells", "Not valid with other offers. New Year's Eve dinner $40",
              "excludes holidays, restaurant week, and other blackout days, including christmas eve, and new year's eve"):
        assert R.holiday_said(t, eve) is None, t
    for t, x in (("not available on Mother's Day, Christmas and New Year's Day", False),
                 ("following major holidays excluded: new year's day, martin luther king jr. day", False),
                 ("major holidays excluded, new year's day through christmas eve", False)):
        assert R.holiday_said(t, nyd) is x, t
    assert R.runs_on_holiday({"title": "New Year's Eve: 2-for-1 pizza", "summary": "Excludes tax."}, eve) is True
    assert R.runs_on_holiday({"title": "New Year's Eve dinner $65", "summary": "Not valid New Year's Eve."}, eve) is None
    for t in ("Closed Christmas, open New Year's Day", "Open New Year's Day, closed Christmas"):
        assert on({**week, "title": f"$5 wells every day. {t}"}, 2027, 1, 1), t
        assert on({**week, "title": f"$5 wells every day. {t}"}, 2026, 12, 25) is None, t


if __name__ == "__main__":
    tests = [(n, f) for n, f in list(globals().items()) if n.startswith("test_") and callable(f)]
    failed = 0
    for n, f in tests:
        try:
            f()
            print(f"PASS {n}")
        except Exception as e:  # noqa: BLE001
            failed += 1
            import traceback
            print(f"FAIL {n}: {e!r}")
            traceback.print_exc()
    print(f"{len(tests) - failed}/{len(tests)} passed")
    sys.exit(1 if failed else 0)
