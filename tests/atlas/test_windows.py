#!/usr/bin/env python3
"""Typed time windows (atlas/windows.py) and the one open-at decision over them (rank.open_at). Offline: a temp graph
filled through store.upsert_deal.

  .venv/bin/python tests/atlas/test_windows.py        (plain asserts; pytest is not required)
"""
import _nomodel  # noqa: F401  (review of #81) first: no test reaches a model (tests/atlas/_nomodel.py)
import json
import os
import random
import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TMP = Path(tempfile.mkdtemp(prefix="atlas-windows-test-"))
os.environ["DEALFINDER_ATLAS_DB"] = str(TMP / "atlas.db")
os.environ["ATLAS_REST_FILE"] = os.path.join(os.path.dirname(os.environ["DEALFINDER_ATLAS_DB"]), "rests.json")  # never the machine's shared rests
sys.path.insert(0, str(ROOT))

os.environ["ATLAS_OSM_EXTRACT"] = "0"  # hermetic: never the machine's local OSM extract (data/cache/osm_extract.sqlite)
from dealfinder.atlas import rank as R, store, windows as W  # noqa: E402

MON = datetime(2026, 11, 30)          # a Monday; no US holiday or eve that week


def at(day: int, h: int, m: int = 0) -> datetime:
    return MON + timedelta(days=day, hours=h, minutes=m)


def put(title, days=None, st=None, en=None, vid="node/1", basis=(), **kw) -> str:
    con = store.connect()
    d = {"scope": "venue", "venue_id": vid, "title": title, "summary": kw.pop("summary", None), "days": days,
         "start_time": st, "end_time": en, "deal_type": kw.pop("deal_type", "happy_hour"), "trust": "confirmed", **kw}
    did = store.upsert_deal(con, d, {"basis": list(basis)}, [{"url": "https://v.example/hh", "page_confirmed": 1}])
    con.commit()
    return did


def row(did) -> dict:
    con = store.connect()
    d = dict(con.execute("SELECT * FROM deals WHERE deal_id=?", (did,)).fetchone())
    d["tags"] = store.deal_tags(con, [did]).get(did, {})
    return d


def served(did) -> dict:
    """The row the way search serves it: windows attached while they match the row."""
    d = row(did)
    ws = W.load(store.connect(), [did]).get(did)
    if ws and ws[0]["sig"] == W.row_sig(d):
        d["windows"] = ws
    return d


def reset():
    con = store.connect()
    for t in ("deals", "tags", "evidence", "time_window"):
        con.execute(f"DELETE FROM {t}")
    con.commit()


def table() -> list:
    return [tuple(r) for r in store.connect().execute("SELECT * FROM time_window ORDER BY deal_id, ord")]


def test_clauses_attach_times_to_their_days():
    tw = W.text_windows
    got = [(c["days"], c["start"], c["end"], c["all_day"]) for c in tw("Happy hour: $7 pints; weekdays 4-7pm, weekends noon-7pm")]
    assert got == [((0, 1, 2, 3, 4), 960, 1140, False), ((5, 6), 720, 1140, False)], got
    got = [(c["days"], c["start"], c["end"]) for c in tw("Happy hour 4-7pm weekdays, 12-4pm weekends")]
    assert got == [((0, 1, 2, 3, 4), 960, 1140), ((5, 6), 720, 960)], got
    got = [(c["days"], c["start"], c["all_day"]) for c in tw("Happy hour Mon-Fri 3-7pm and all day Saturday")]
    assert got == [((0, 1, 2, 3, 4), 900, False), ((5,), None, True)], got
    got = [(c["days"], c["start"]) for c in tw("Mon-Fri 3-5pm & 9-11pm $5 wells")]
    assert got == [((0, 1, 2, 3, 4), 900), ((0, 1, 2, 3, 4), 1260)], "a second time with no day of its own keeps the day"
    # issue #11: "Thrs"; a product named after a day; "Tuesday-style"; "all day Tuesday, 11am-9pm" is one window
    assert [c["days"] for c in tw("Mon-Thrs 4-6pm, Fri 3-5pm")] == [(0, 1, 2, 3), (4,)]
    assert [c["days"] for c in tw("Saturday football: bucket of Sun Cruiser $34, 1pm-midnight")] == [(5,)]
    assert [c["days"] for c in tw("$2 street tacos all day Tuesday-style, every day")] == [(0, 1, 2, 3, 4, 5, 6)]
    assert [(c["start"], c["all_day"]) for c in tw("$1 off everything all day Tuesday, 11am-9pm")] == [(660, False)]
    assert tw("Happy hour 4-7pm except Fridays, weekends 2-5pm") == [], "exceptions are not guessed at"
    from dealfinder.atlas import venues   # issue #11: a venue's own "Mon-Thrs" hours lost Tue-Thu
    assert venues.hours_from_page("Hours: Mon-Thrs 11am-10pm, Fri-Sun 11am-11pm") == "Mo-Th 11:00-22:00; Fr-Su 11:00-23:00"


def test_a_squeezed_row_gains_its_second_window_and_answers_change_only_there():
    reset()
    did = put("Domestic light beer happy hour, Mon-Fri 4-8pm and weekends 12-8pm", [0, 1, 2, 3, 4], "16:00", "20:00")
    ws = W.load(store.connect(), [did])[did]
    assert [(w["days"], w["start_time"], w["end_time"], w["source"]) for w in ws] == \
        [([0, 1, 2, 3, 4], "16:00", "20:00", "row"), ([5, 6], "12:00", "20:00", "text")], ws
    assert ws[1]["source_text"] == "weekends 12-8pm" and ws[0]["days_basis"] == "stated" and ws[1]["hours_basis"] == "stated"
    old, new, venue = row(did), served(did), {"name": "Bar", "amenity": "bar"}
    sat = at(5, 14)
    assert R.time_status(old, venue, sat)["status"] == "other_day", "the packed row lost the weekend"
    ts = R.time_status(new, venue, sat)
    assert ts["status"] == "on_now" and ts["text"] == "on now until 8pm", ts
    assert R.time_status(new, venue, at(0, 17))["text"] == "on now until 8pm"
    assert R.schedule_text(new) == "Mon-Fri 4-8pm; Sat-Sun noon-8pm", R.schedule_text(new)
    assert R.daypart_match(new, ["happy_hour"], sat.date(), venue)


def test_2026_12_22_a_window_the_words_call_all_day_is_not_given_the_other_days_hours():
    """The answer said "Mon-Fri 3-6pm; Sun 3-6pm" for "Mon-Fri 3-6pm, Sun all day"."""
    venue = {"name": "Bar", "amenity": "bar"}
    for note in ("", " (not valid at the airport)"):
        reset()
        d = served(put(f"Happy hour $4 beers, Mon-Fri 3-6pm, Sun all day{note}", [0, 1, 2, 3, 4], "15:00", "18:00"))
        d["windows"] = [d["windows"][0], {**d["windows"][0], "ord": 1, "days": [6], "start_time": None, "end_time": None,
                                          "hours_basis": "all_day", "source_text": "page_set: $4 beers"}]
        assert R.schedule_text(d) == "Mon-Fri 3-6pm; Sun all day", R.schedule_text(d)
        assert R.time_status(d, venue, at(6, 20))["status"] != "other_day" and R.time_status(d, venue, at(5, 16))["status"] == "other_day"
        same = {**d, "windows": [d["windows"][0], {**d["windows"][1], "days": d["windows"][0]["days"]}]}
        assert "all day" not in R.schedule_text(same), "days with hours of their own keep them"
        for ws in ([d["windows"][1]], [d["windows"][0], {**d["windows"][1], "source_text": "weekend off right, all day this"}]):
            # its words call Sunday all day (rank._all_day_then); with an exception in them they are not read
            assert ("Sun all day" in R.schedule_text({**d, "windows": ws})) == (not note), (note, R.schedule_text({**d, "windows": ws}))
        d["title"] = d["summary"] = "Happy hour $4 beers, Mon-Fri 3-6pm and Sunday"
        assert R.schedule_text(d) == "Mon-Fri 3-6pm; Sun all day", "the page read said it, whatever our words say"


def test_siblings_and_unmatched_rows_get_nothing_added():
    reset()
    t = "Happy hour: $7 draft pints, $8 well drinks; weekdays 4-7pm, weekends noon-7pm"
    a = put(t, [0, 1, 2, 3, 4], "16:00", "19:00")
    b = put(t, [5, 6], "12:00", "19:00")      # ingest split it already: the first row is rewritten without the weekend
    con = store.connect()
    assert con.execute("SELECT COUNT(*) FROM time_window WHERE deal_id IN (?,?)", (a, b)).fetchone()[0] == 2
    # the words state two schedules and neither is the row's: nothing is guessed
    c = put("Happy hour Mon-Fri 3-7pm and all day Saturday: $5 drafts", [0, 1, 2, 3, 4, 5], "15:00", "00:00", vid="node/2")
    assert len(W.load(con, [c])[c]) == 1


def test_every_deal_has_a_window_and_unknown_is_explicit():
    reset()
    ids = [put("Taco Tuesday $3 tacos", [1], deal_type="price_point"),
           put("Happy hour sips from $4", basis=("days_unstated", "hours_unstated"), vid="node/3"),
           put("$5 burgers 11am-3pm", None, "11:00", "15:00", basis=("days_unstated",), vid="node/4", deal_type="price_point"),
           put("Late-night $4 drafts 10pm-2am", [4, 5], "22:00", "02:00", vid="node/5")]
    ws = W.load(store.connect(), ids)
    assert all(ws.get(i) for i in ids), "every deal has at least one window"
    w = {i: ws[i][0] for i in ids}
    assert (w[ids[1]]["days_basis"], w[ids[1]]["hours_basis"]) == ("unstated", "unstated"), "the explicit unknown state"
    assert (w[ids[2]]["days_basis"], w[ids[2]]["hours_basis"]) == ("unstated", "stated")
    assert w[ids[3]]["crosses_midnight"] == 1 and w[ids[0]]["days"] == [1] and w[ids[0]]["hours_basis"] in ("all_day", "unstated")


def test_backfill_twice_is_the_same_and_repairs_rows_changed_behind_its_back():
    reset()
    put("Domestic light beer happy hour, Mon-Fri 4-8pm and weekends 12-8pm", [0, 1, 2, 3, 4], "16:00", "20:00")
    did = put("Happy hour 5-7pm", None, "17:00", "19:00", vid="node/6")
    con = store.connect()
    con.execute("DELETE FROM time_window")
    con.commit()
    first = W.backfill(con)
    snap = table()
    second = W.backfill(con)
    assert table() == snap and second["changed"] == 0 and first["changed"] == 2, (first, second)
    assert first["multi"] == 1 and first["windows"] == 3
    # a write path that updates the row directly: search no longer trusts the stale windows; the backfill fixes them
    con.execute("UPDATE deals SET start_time='16:00' WHERE deal_id=?", (did,))
    con.commit()
    assert "windows" not in served(did) and R.window_views(served(did)) == [served(did)]
    assert W.backfill(con)["changed"] == 1 and served(did)["windows"][0]["start_time"] == "16:00"
    assert W.backfill(con)["changed"] == 0


def test_open_at_agrees_with_the_old_logic_on_single_window_rows():
    """Property: a row whose only window is its packed one gets the same time_status from its typed window as from
    the packed fields, at every hour of a week (random rows, the typed path forced)."""
    reset()
    rnd = random.Random(7)
    venues = [{"name": "Bar", "amenity": "bar"}, {"name": "Cafe", "amenity": "cafe", "opening_hours": "Mo-Fr 07:00-15:00"},
              {"name": "Spot", "amenity": "restaurant", "opening_hours": "Tu-Su 11:00-23:00; Fr,Sa 11:00-26:00"}]
    titles = ["Happy hour $5 drafts", "Taco night $3 tacos", "Lunch special $12", "$1 oysters", "Brunch $20 bottomless"]
    ids = []
    for i in range(60):
        days = rnd.choice([None, [0, 1, 2, 3, 4], [4, 5], [rnd.randrange(7)], [5, 6]])
        st = rnd.choice([None, "11:00", "15:00", "16:00", "21:00", "22:30"])
        en = rnd.choice([None, "14:00", "18:00", "19:00", "01:00", "02:00"]) if st or rnd.random() < 0.3 else None
        basis = rnd.choice([(), ("days_unstated",), ("hours_unstated",), ("days_unstated", "hours_unstated")])
        if days:
            basis = tuple(b for b in basis if b != "days_unstated")
        ids.append(put(f"{rnd.choice(titles)} #{i}", days, st, en, vid=f"node/p{i}", basis=basis))
    real = R.window_views

    def forced(deal):          # no shortcut: read every row from its typed window
        out = []
        for w in deal["windows"]:
            days = list(R._jlist(w.get("days"))) or None
            if days is None and w.get("days_basis") == "daily" and "days_unstated" in R._basis(deal):
                days = list(range(7))
            v = {**deal, "days": days, "start_time": w["start_time"], "end_time": w["end_time"]}
            v.pop("windows", None)
            out.append(v)
        return out
    n = 0
    try:
        for i, did in enumerate(ids):
            old, new, v = row(did), served(did), venues[i % 3]
            assert len(new["windows"]) == 1
            for h in range(0, 168, 3):
                t = at(0, h)
                R.window_views = real
                a = R.time_status(old, v, t)
                R.window_views = forced
                b = R.time_status(new, v, t)
                assert a == b, (old["title"], t, a, b)
                n += 1
    finally:
        R.window_views = real
    assert n == 60 * 56


def test_end_misread_by_twelve_hours_is_put_right_from_its_own_words():
    d = {"deal_id": "x", "scope": "venue", "venue_id": "v", "title": "$9 lunch special 11am-2pm", "days": json.dumps([0, 1]),
         "start_time": "11:00", "end_time": "02:00", "tags": {}}
    w = W.derive(d)[0]
    assert (w["start_time"], w["end_time"], w["source"], w["crosses_midnight"]) == ("11:00", "14:00", "text", 0), w
    real = dict(d, title="$5 wells 11am-2am")
    assert W.derive(real)[0]["end_time"] == "02:00", "a stated late close is not a misread"


BAR = {"name": "Bar", "amenity": "bar"}


def _deal(title, days=None, st=None, en=None, basis=(), **kw) -> dict:
    """A deal the way search serves it: its typed windows derived and attached (the read path)."""
    d = {"deal_id": kw.pop("deal_id", "t1"), "scope": "venue", "venue_id": "v", "title": title, "status": "active",
         "days": json.dumps(days) if days else None, "start_time": st, "end_time": en, "trust": "confirmed",
         "tags": {"basis": list(basis)}, **kw}
    W.attach([d], {d["deal_id"]: W.derive(d)})
    assert d.get("windows"), d
    return d


def _st(d, t, venue=BAR):
    r = R.time_status(d, venue, t)
    return r and r["status"]


def test_midnight_all_day_until_close_wrapping_days_and_dates():
    fri = _deal("Late night $4 drafts Fri 10pm-2am", [4], "22:00", "02:00")      # 2026-12-04 is a Friday
    assert fri["windows"][0]["crosses_midnight"] == 1
    assert _st(fri, datetime(2026, 12, 4, 23)) == "on_now"
    assert _st(fri, datetime(2026, 12, 5, 1)) == "on_now", "Saturday 1am is Friday night's window"
    assert _st(fri, datetime(2026, 12, 4, 1)) == "later_today", "Friday 1am is Thursday night: not on"
    assert _st(fri, datetime(2026, 12, 5, 2)) == "other_day" and _st(fri, datetime(2026, 12, 6, 1)) == "other_day"
    mid = _deal("Happy hour 9pm-midnight", [4], "21:00", "00:00")
    assert mid["windows"][0]["crosses_midnight"] == 0, "an end of midnight is the end of the same day"
    assert _st(mid, datetime(2026, 12, 4, 23, 59)) == "on_now" and _st(mid, datetime(2026, 12, 5, 0, 0)) == "other_day"
    # a day range that wraps the week, stated only in the words of a row with no days
    thu_sun = _deal("Happy hour Thu-Sun 4-7pm", basis=("days_unstated", "hours_unstated"))
    w = thu_sun["windows"][0]
    assert (w["days"], w["start_time"], w["end_time"], w["source"]) == ([3, 4, 5, 6], "16:00", "19:00", "text"), w
    assert _st(thu_sun, datetime(2026, 12, 6, 17)) == "on_now" and _st(thu_sun, datetime(2026, 12, 7, 17)) == "other_day"
    assert R.schedule_text(thu_sun) == "Thu-Sun 4-7pm"
    late = _deal("Late night Sun-Thu 10pm-1am", basis=("days_unstated", "hours_unstated"))
    assert _st(late, datetime(2026, 12, 7, 0, 30)) == "on_now", "Monday 00:30 is Sunday night's window"
    assert _st(late, datetime(2026, 12, 5, 0, 30)) != "on_now", "Saturday 00:30 is Friday night: not in Sun-Thu"
    tue = _deal("Taco Tuesday $2 tacos all day", [1])
    assert tue["windows"][0]["hours_basis"] == "all_day"
    assert _st(tue, datetime(2026, 12, 1, 10)) in ("on_now", "later_today") and _st(tue, datetime(2026, 12, 2, 10)) == "other_day"
    # "until close": a start and no end. Late at night it is on only where the venue's hours say it is still open
    uc = _deal("Happy hour 9pm until close", [4], "21:00", None)
    assert uc["windows"][0]["hours_basis"] == "start_only"
    assert _st(uc, datetime(2026, 12, 4, 23)) == "on_now"
    assert _st(uc, datetime(2026, 12, 5, 1), {**BAR, "opening_hours": "Fr 17:00-02:00"}) == "on_now"
    assert _st(uc, datetime(2026, 12, 5, 1)) != "on_now", "no hours known: not claimed on past midnight"
    # dated range: off before, on the last day, gone after; a crossing window still runs into the day after valid_to
    dr = _deal("Holiday special 5-8pm", None, "17:00", "20:00", valid_from="2026-12-01", valid_to="2026-12-24")
    assert _st(dr, datetime(2026, 11, 30, 18)) == "other_day" and _st(dr, datetime(2026, 12, 24, 18)) == "on_now"
    assert R.time_status(dr, BAR, datetime(2026, 12, 25, 18)) is None
    nye = _deal("NYE $5 champagne 10pm-2am", None, "22:00", "02:00", valid_from="2026-12-31", valid_to="2026-12-31")
    assert _st(nye, datetime(2027, 1, 1, 1)) == "on_now" and R.time_status(nye, BAR, datetime(2027, 1, 1, 3)) is None
    # holidays (the warning itself: search._shape)
    wk = _deal("Happy hour Mon-Fri 4-7pm", [0, 1, 2, 3, 4], "16:00", "19:00")
    # (2026-12-25) a weekday deal on Thanksgiving keeps its standing; one that leaves holidays out does not
    assert _st(wk, datetime(2026, 11, 26, 17)) == _st(wk, datetime(2026, 11, 25, 17)) == "on_now"
    assert _st({**wk, "title": "$5 wells, except holidays"}, datetime(2026, 11, 26, 17)) == "unconfirmed"
    # the second window crosses midnight too
    two = _deal("Late night: Thu 9pm-midnight, Fri-Sat 10pm-2am", [3], "21:00", "00:00")
    assert [(w["days"], w["crosses_midnight"]) for w in two["windows"]] == [([3], 0), ([4, 5], 1)], two["windows"]
    assert _st(two, datetime(2026, 12, 6, 1)) == "on_now" and _st(two, datetime(2026, 12, 4, 1)) == "later_today"
    assert R.schedule_text(two) == "Thu 9pm-midnight; Fri-Sat 10pm-2am"


def test_now_is_the_venues_local_clock_across_us_time_zones_and_dst():
    from zoneinfo import ZoneInfo
    from dealfinder.atlas import search as S
    hh = _deal("Happy hour Mon-Fri 4-7pm", [0, 1, 2, 3, 4], "16:00", "19:00")
    cities = {"New York": (40.7128, -74.0060, "America/New_York"), "San Diego": (32.7157, -117.1611, "America/Los_Angeles"),
              "Tucson": (32.2226, -110.9747, "America/Phoenix"), "Little Rock": (34.7465, -92.2896, "America/Chicago"),
              "Denver": (39.7392, -104.9903, "America/Denver")}
    for name, (lat, lon, zone) in cities.items():
        assert getattr(S.tz_for(lat, lon), "key", None) == zone, (name, S.tz_for(lat, lon))

    def at_utc(name, iso):
        z = S.tz_for(*cities[name][:2])
        return _st(hh, datetime.fromisoformat(iso).astimezone(z))
    # winter, Monday 2026-11-30 23:30 UTC: 6:30pm NY (on), 3:30pm San Diego (soon), 4:30pm Tucson (on), 5:30pm Little Rock
    w = {c: at_utc(c, "2026-11-30T23:30:00+00:00") for c in cities}
    assert w == {"New York": "on_now", "San Diego": "starts_soon", "Tucson": "on_now", "Little Rock": "on_now",
                 "Denver": "on_now"}, w
    # summer, Monday 2026-07-06 22:30 UTC: Tucson keeps MST (3:30pm, not yet) while Denver is on MDT (4:30pm, on)
    s = {c: at_utc(c, "2026-07-06T22:30:00+00:00") for c in cities}
    assert s["Tucson"] == "starts_soon" and s["Denver"] == "on_now" and s["New York"] == "on_now" and \
        s["Little Rock"] == "on_now" and s["San Diego"] != "on_now", s
    # DST change nights, Sat 10pm-2am in New York
    ny, utc = ZoneInfo("America/New_York"), ZoneInfo("UTC")
    sat = _deal("Late night Sat 10pm-2am", [5], "22:00", "02:00")
    ask = lambda iso: _st(sat, datetime.fromisoformat(iso).replace(tzinfo=utc).astimezone(ny))  # noqa: E731
    assert ask("2026-03-08T06:30") == "on_now", "1:30am EST, before the clocks go forward"
    assert ask("2026-03-08T07:30") != "on_now", "3:30am EDT: 2am has passed on the wall clock"
    assert ask("2026-11-01T05:30") == "on_now" and ask("2026-11-01T06:30") == "on_now", "1:30am twice in the fall"
    assert ask("2026-11-01T07:30") != "on_now", "2:30am EST: over"


def test_an_all_day_day_does_not_take_the_other_days_hours():
    """"4-6pm, all day Monday", stored as a Monday row with no hours, took 4-6pm from its title at the write."""
    reset()
    hh = "Happy hour $5 drafts"
    for title, summary, days, want in (
            (f"{hh}, Tue-Fri 4-6pm, all day Monday", None, [0], (None, None, "all_day")),
            (hh, "Happy hour every day 5-6pm, and all day Sunday.", [6], (None, None, "all_day")),
            (hh, "Monday-Friday 3pm-7pm and all day Saturday and Sunday.", [5, 6], (None, None, "all_day")),
            (f"{hh}, all day Tuesday, 11am-9pm", None, [1], ("11:00", "21:00", "stated")),
            (f"{hh}, all day Monday, Tue-Fri 4-6pm", None, [1, 2, 3, 4], ("16:00", "18:00", "stated")),
            (hh, "Happy hour Monday 4-6pm.", [0], ("16:00", "18:00", "stated"))):
        did = put(title, days, vid="node/ad", summary=summary)
        w = W.load(store.connect(), [did])[did][0]
        assert (w["start_time"], w["end_time"], w["hours_basis"]) == want, (title, summary, dict(w))
        full = R.with_text_schedule(row(did))
        assert (full["start_time"], full["end_time"]) == want[:2], (title, summary)


def test_the_all_day_repair_derives_again_and_undoes():
    from dealfinder.atlas import window_fixes as F
    reset()
    con = store.connect()
    did = put("Happy hour $5 drafts, Tue-Fri 4-6pm, all day Monday", [0], vid="node/ad")
    put("Happy hour $5 drafts, Tue-Fri 4-6pm, all day Monday", [1, 2, 3, 4], "16:00", "18:00", vid="node/ad")
    con.execute("UPDATE time_window SET start_time='16:00', end_time='18:00', hours_basis='stated', source='text' WHERE deal_id=?", (did,))
    con.commit()
    before, log = table(), str(TMP / "allday.jsonl")
    assert [d["deal_id"] for d in F.run(con, "all-day", "dry-run")["decisions"]] == [did]
    F.run(con, "all-day", "apply", log=log)
    assert [r[3:6] for r in table() if r[0] == did][0][:2] != ("16:00", "18:00")
    assert W.load(con, [did])[did][0]["hours_basis"] == "all_day" and F.run(con, "all-day", "dry-run")["fill"] == 0
    assert F.run(con, "all-day", "undo", log=log)["undone"] == 1 and table() == before


def test_unknown_rows_are_hedged_not_hidden_and_words_complete_the_row():
    u = _deal("Happy hour sips from $4", basis=("days_unstated", "hours_unstated"))
    w = u["windows"][0]
    assert (w["days_basis"], w["hours_basis"], w["source"]) == ("unstated", "unstated", "row")
    ts = R.time_status(u, BAR, datetime(2026, 12, 2, 17))
    assert ts["status"] == "unconfirmed" and ts["certainty"] == "unconfirmed" and ts["text"] == "days and hours not listed", ts
    assert R.daypart_match(u, ["happy_hour"], datetime(2026, 12, 2).date(), BAR), "not hidden from a happy-hour ask"
    # a row with neither stored, whose own words state them: the typed row says so (search used to redo this per ask)
    c = _deal("Happy hour tacos $4", basis=("days_unstated", "hours_unstated"),
              summary="The lounge's happy hour page gives Monday-Sunday 4:30-8:00 p.m.")
    w = c["windows"][0]
    assert (w["days"], w["days_basis"], w["start_time"], w["end_time"], w["hours_basis"], w["source"]) == \
        (None, "daily", "16:30", "20:00", "stated", "text"), w
    assert R.schedule_text(c) == "daily 4:30-8pm" and _st(c, datetime(2026, 12, 2, 17)) == "on_now"
    # an everyday menu price: "everyday" in its summary is not a schedule (rank.with_text_schedule's rule holds)
    m = _deal("$8 buffalo wings", basis=("days_unstated", "hours_unstated", "everyday_value"),
              summary="Everyday staple price: buffalo wings at $8")
    assert (m["windows"][0]["days_basis"], m["windows"][0]["source"]) == ("unstated", "row")


def test_parity_typed_read_path_against_packed_fields():
    """Property: on random single-window rows the typed read path (window_views over the attached windows) gives the
    same time_status, schedule_text and daypart_match as the packed fields completed from the words (the pre-window
    logic), at every 3 hours of a week."""
    rnd = random.Random(11)
    venues = [BAR, {"name": "Cafe", "amenity": "cafe", "opening_hours": "Mo-Fr 07:00-15:00"},
              {"name": "Spot", "amenity": "restaurant", "opening_hours": "Tu-Su 11:00-23:00; Fr,Sa 11:00-26:00"}]
    titles = ["Happy hour $5 drafts", "Taco night $3 tacos", "Lunch special $12 weekdays 11am-3pm", "$1 oysters 4-6pm",
              "Brunch $20 bottomless Sat & Sun", "Late night $4 wells 10pm-2am", "Happy hour daily 3-6pm", "$2 tacos all day"]
    n = 0
    for i in range(120):
        days = rnd.choice([None, [0, 1, 2, 3, 4], [4, 5], [rnd.randrange(7)], [5, 6]])
        st = rnd.choice([None, None, "11:00", "15:00", "16:00", "21:00", "22:30"])
        en = rnd.choice([None, "14:00", "18:00", "19:00", "01:00", "02:00"]) if st or rnd.random() < 0.3 else None
        basis = rnd.choice([(), ("days_unstated",), ("hours_unstated",), ("days_unstated", "hours_unstated")])
        basis = tuple(b for b in basis if not (days and b == "days_unstated"))
        typed = _deal(f"{rnd.choice(titles)} #{i}", days, st, en, basis=basis, deal_id=f"p{i}")
        if len(typed["windows"]) > 1:
            continue
        packed = {k: v for k, v in typed.items() if k not in ("windows", "_wkey")}
        served = R.with_text_schedule(packed)       # what rank._score_row hands match_detail / daypart_match
        v = venues[i % 3]
        assert R.schedule_text(typed, v) == R.schedule_text(packed, v), (typed["title"], typed["windows"])
        for h in range(0, 168, 3):
            t = at(0, h)
            assert R.time_status(typed, v, t) == R.time_status(packed, v, t), (typed["title"], t)
            assert R.daypart_match(typed, ["happy_hour", "late_night"], t.date(), v) == \
                R.daypart_match(served, ["happy_hour", "late_night"], t.date(), v)
            n += 1
    assert n > 100 * 56, n


def test_property_every_write_path_leaves_served_windows_true_to_the_row():
    """Property: after any sequence of the writes the ingest, re-find, repair, retag, purge, dedupe and restore paths
    make (most bypass store.upsert_deal: direct UPDATEs of the row, its tags, its status, its owner; deletes;
    INSERT OR REPLACE), what search attaches (windows.attach) is never stale: the windows it serves are the ones
    derive() gives the row as it is now (a second window only while no active sibling holds it), else nothing and
    the row is read from its packed fields. After the daily backfill every row is served its windows again."""
    reset()
    rnd = random.Random(5)
    titles = ["Domestic light beer happy hour, Mon-Fri 4-8pm and weekends 12-8pm", "Happy hour 5-7pm",
              "Happy hour: $7 pints; weekdays 4-7pm, weekends noon-7pm", "Taco Tuesday $3 tacos", "Happy hour sips from $4"]
    ids = [put(titles[0], [0, 1, 2, 3, 4], "16:00", "20:00"), put(titles[1], None, "17:00", "19:00"),
           put(titles[2], [0, 1, 2, 3, 4], "16:00", "19:00", vid="node/2"), put(titles[3], [1], vid="node/3"),
           put(titles[4], basis=("days_unstated", "hours_unstated"), vid="node/4")]
    con = store.connect()

    def check(after_backfill=False):
        rows = [dict(r) for r in con.execute("SELECT * FROM deals")]
        tags = store.deal_tags(con, [r["deal_id"] for r in rows])
        for r in rows:
            r["tags"] = tags.get(r["deal_id"], {})
        active = [r for r in rows if r["status"] == "active"]
        W.attach(active, W.load(con, [r["deal_id"] for r in active]))
        for r in active:
            sibs = [(s["days"], s["start_time"], s["end_time"]) for s in active
                    if s["deal_id"] != r["deal_id"] and W.owner(s) == W.owner(r)]
            want = [{k: w[k] for k in W.COLS if k != "deal_id"} for w in W.derive(r, sibs)]
            got = [{k: w[k] for k in W.COLS if k != "deal_id"} for w in r.get("windows") or []]
            if after_backfill:
                assert got == want, (r["title"], got, want)
            else:
                assert got == want[:len(got)], ("stale windows served", r["title"], got, want)
    ops = 0
    for step in range(400):
        did = rnd.choice(ids)
        op = rnd.randrange(12)
        if op == 0:
            con.execute("UPDATE deals SET title=? WHERE deal_id=?", (rnd.choice(titles), did))     # repair / re-find
        elif op == 1:
            con.execute("UPDATE deals SET summary=? WHERE deal_id=?", (rnd.choice([None, "Daily 3-6pm", "Sat 1-4pm"]), did))
        elif op == 2:
            con.execute("UPDATE deals SET days=? WHERE deal_id=?", (rnd.choice([None, "[0, 1, 2, 3, 4]", "[5, 6]", "[1]"]), did))
        elif op == 3:
            con.execute("UPDATE deals SET start_time=?, end_time=? WHERE deal_id=?",
                        rnd.choice([(None, None), ("16:00", "20:00"), ("12:00", "20:00"), ("22:00", "02:00")]) + (did,))
        elif op == 4:                                   # retag: the basis markers change, nothing else
            con.execute("DELETE FROM tags WHERE deal_id=? AND dim='basis'", (did,))
            for b in rnd.choice([(), ("days_unstated",), ("days_unstated", "hours_unstated")]):
                con.execute("INSERT OR IGNORE INTO tags VALUES (?,?,?)", (did, "basis", b))
        elif op == 5:                                   # purge / dedupe / expiry
            con.execute("UPDATE deals SET status=? WHERE deal_id=?", (rnd.choice(["expired", "rejected"]), did))
        elif op == 6:                                   # restore
            con.execute("UPDATE deals SET status='active' WHERE deal_id=?", (did,))
        elif op == 7:                                   # a sibling stored behind write_windows' back (INSERT OR REPLACE)
            r = dict(con.execute("SELECT * FROM deals WHERE deal_id=?", (did,)).fetchone())
            r["deal_id"] = f"sib{step}"
            r["days"], r["start_time"], r["end_time"] = "[5, 6]", "12:00", "20:00"
            con.execute(f"INSERT OR REPLACE INTO deals ({','.join(r)}) VALUES ({','.join('?' * len(r))})", list(r.values()))
            ids.append(r["deal_id"])
        elif op == 8:                                   # venue merge moves deals to another venue
            con.execute("UPDATE deals SET venue_id=? WHERE deal_id=?", (rnd.choice(["node/1", "node/2", "node/9"]), did))
        elif op == 9:
            con.execute("UPDATE deals SET valid_to=? WHERE deal_id=?", (rnd.choice([None, "2026-12-24"]), did))
        elif op == 10:                                  # an ingest write (upsert_deal / write_windows)
            W.write_windows(con, did)
        else:
            con.execute("DELETE FROM deals WHERE deal_id=?", (did,))
            ids.remove(did) if len(ids) > 2 else None
        con.commit()
        check()
        ops += 1
        if step % 50 == 49:
            W.backfill(con)
            check(after_backfill=True)
    assert ops == 400


def test_team_trigger_removal_keeps_every_stored_sig_and_drops_only_an_empty_table():
    """(2026-11-24) Team-triggered promotions are removed. A row's window signature is the one stored before (its
    last element was "has a trigger", always False on live), so no stored window falls back to its packed fields;
    schema 13 drops `deal_triggers` only when it holds no row."""
    import hashlib
    import sqlite3
    reset()
    did = put("Happy hour $5 drafts", days=json.dumps([0, 1, 2]), st="16:00", en="19:00", basis=("special_price",))
    d = row(did)
    old = json.dumps([[0, 1, 2], "16:00", "19:00", None, None, "Happy hour $5 drafts", None, ["special_price"], False])
    assert W.row_sig(d) == hashlib.sha1(old.encode()).hexdigest()[:12]
    keep_db = store.DB
    try:
        for n, rows in ((0, []), (1, [("x1", "mlb:padres", "the day after the Padres win")])):
            p = TMP / f"triggers{n}.db"
            c = sqlite3.connect(p)
            c.execute("CREATE TABLE deal_triggers (deal_id TEXT PRIMARY KEY, subject TEXT, trigger TEXT NOT NULL)")
            c.execute("CREATE INDEX deal_triggers_subject ON deal_triggers(subject)")
            c.executemany("INSERT INTO deal_triggers VALUES (?,?,?)", rows)
            c.commit()
            c.close()
            store.DB = p
            con = store.connect()
            have = con.execute("SELECT name FROM sqlite_master WHERE name LIKE 'deal_triggers%'").fetchall()
            if rows:
                assert len(have) == 2 and con.execute("SELECT COUNT(*) FROM deal_triggers").fetchone()[0] == 1
            else:
                assert have == [], have
            assert con.execute("SELECT v FROM meta WHERE k='schema_version'").fetchone()[0] == str(store.SCHEMA_VERSION)
    finally:
        store.DB = keep_db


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
