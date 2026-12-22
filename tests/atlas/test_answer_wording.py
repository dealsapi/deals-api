#!/usr/bin/env python3
"""Answer wording found wrong by the random-city eval, evening run of 2026-12-15 (docs/eval/
TOP10-RANDOM-CITIES-2026-12-15.md on the eval/top10-random-cities branch, evidence in
top10-random-cities-2026-12-15/evening/responses/). Each test rebuilds the served rows from that evidence: the venue, its
stored days and hours, its stored tier and tier reasons (read off the live store on 2026-12-15), and the asked moment.

1. Baltimore, 17:30 ET: 7 of 8 happy-hour rows read "times not confirmed" while the venue's page lists the hours
   (the letter-spaced quote of one of them: tests/atlas/test_tiers.py test_rule_v12_a_letter_spaced_quote...).
2. The opening line said "No happy hour deal is confirmed on right now" above those rows.
3. Ridge Grill (Tulsa), 4-6pm happy hour, days not listed, asked at 17:30 CT: "listed for another time: 4-6pm".
4. Tuesday-only specials did not say "Tuesday".
5. The happy-hour answer's first page held 8 rows; /tools.json promises 10.

Offline: a temp graph DB, venues stubbed, coverage stubbed ("fresh").

    .venv/bin/python tests/atlas/test_answer_wording.py        (plain asserts; pytest is not required)
"""
import _nomodel  # noqa: F401  first: no test reaches a model (tests/atlas/_nomodel.py)
import os
import re
import sys
import tempfile
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PLAIN_BANNED = re.compile(r"check before you go|not (?:yet )?confirmed|unconfirmed|times not|likely|possibly|leads to check|"
                          r"check this branch|no confirmed", re.I)
TMP = Path(tempfile.mkdtemp(prefix="atlas-wording-test-"))
os.environ["DEALFINDER_ATLAS_DB"] = str(TMP / "atlas.db")
os.environ["ATLAS_REST_FILE"] = str(TMP / "rests.json")
os.environ["ATLAS_OSM_EXTRACT"] = "0"
os.environ.pop("DEALFINDER_PUBLIC", None)
os.environ.pop("ATLAS_DISCOVER", None)
sys.path.insert(0, str(ROOT))

venues_stub = types.ModuleType("dealfinder.atlas.venues")
venues_stub.tz_of = lambda lat, lon: "America/New_York" if lon > -85 else "America/Chicago"
venues_stub.area_label = lambda lat, lon: "Testville"
venues_stub._label_key = lambda lat, lon: (lat, lon)
venues_stub._meta_get = lambda k: "Testville"
venues_stub.geocode_place = lambda text: None
sys.modules["dealfinder.atlas.venues"] = venues_stub

from dealfinder.atlas import ontology as _ONT, rank as R, search as S, store, tiers as T  # noqa: E402

_ONT.holiday_on = lambda day: None          # an ordinary Tuesday, whatever the calendar says
AT = datetime(2026, 12, 15, 23, 30, tzinfo=timezone.utc)      # 17:30 CT; the Baltimore asks were at 22:30 UTC
BAL_AT = datetime(2026, 12, 15, 22, 30, tzinfo=timezone.utc)  # 17:30 ET, a Tuesday
READ = "2026-12-15T15:00:00+00:00"


def _reads(lat, lon, venues, deal_venues=None):
    n = max(1, len(venues))
    at = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    return {"sites": n, "read": n, "last_read": at, "searched_at": at, "area": None, "searched": True,
            "other": {"sites": n, "screened": n, "half_screened_by": at, "last_screened": at}}


S.site_reads = _reads
S.map_state = lambda lat, lon, radius_m: "loaded" if S._nearby(lat, lon, radius_m) else "empty"

con = store.connect()
_n = [0]
BAL = (39.2868, -76.6136)                    # Inner Harbor, Light St & Pratt St
BA = (36.0526, -95.7909)                     # Broken Arrow, Main St & Broadway


def venue(base, north_m, east_m, name, amenity="restaurant"):
    _n[0] += 1
    lat, lon = base[0] + north_m / 111_000, base[1] + east_m / (111_000 * 0.78)
    vid = f"node/{_n[0]}"
    con.execute("INSERT INTO venues (venue_id,name,norm_name,amenity,lat,lon,cell,website,addr,source,fetched_at) VALUES "
                "(?,?,?,?,?,?,?,?,?,'osm',?)", (vid, name, store.norm(name), amenity, lat, lon, store.cell_of(lat, lon),
                                                f"https://v{_n[0]}.example/", f"{_n[0]} Main St", store.now_iso()))
    return vid


def deal(vid, title, days, start, end, tier, reasons, deal_type="happy_hour", dayparts=("happy_hour",),
         cats=("drinks",), basis=("time_limited",)):
    d = {"scope": "venue", "venue_id": vid, "title": title, "deal_type": deal_type, "days": days,
         "start_time": start, "end_time": end, "trust": "confirmed"}
    d["value"] = R.value_of(d)
    url = f"https://v{vid.split('/')[1]}.example/specials"
    did = store.upsert_deal(con, d, {"daypart": list(dayparts), "category": list(cats), "basis": list(basis)},
                            [{"url": url, "kind": "venue_site", "quote": title.lower(), "page_confirmed": 1}])
    T.write(con, did, tier, reasons, {}, url, READ)
    con.commit()
    return did


WD = [0, 1, 2, 3, 4]
# Baltimore's evening happy-hour page, as stored (deals.days/start/end, deal_tier.reasons; live store 2026-12-15)
HH = {
    "hard_rock": deal(venue(BAL, -100, 520, "Hard Rock Cafe"), "Happy hour Mon-Fri 3-6pm: eats $8-$10, drinks $5-$7",
                      WD, "15:00", "18:00", "stated", ["multi_branch"]),
    "homeslyce": deal(venue(BAL, 780, -200, "HomeSlyce Pizza Bar", "bar"),
                      "Weekday happy hour 3-6pm: $3 off wings, tenders & chicken quesadillas; $5 wines & craft beers",
                      WD, "15:00", "18:00", "stated", ["identity_multi_location"]),
    "rusty": deal(venue(BAL, -500, 520, "Rusty Scupper"),
                  "Happy hour Mon-Fri 4-6pm: $13 crab hush puppies, $14 Nashville hot wings, $18 burger",
                  WD, "16:00", "18:00", "stated", ["no_offer_words", "identity_unknown"]),
    "nola": deal(venue(BAL, -1060, 50, "Nola"), "Mon-Fri 4-7pm happy hour: $8 crushes, $6 raw oysters, $10 charbroiled oysters",
                 WD, "16:00", "19:00", "stated", ["identity_unknown"]),
    "watershed": deal(venue(BAL, -1100, -30, "Watershed", "bar"),
                      "Mon-Fri 3-6pm happy hour: $3 16oz beer, $8 16oz crushes, $7 wine",
                      WD, "15:00", "18:00", "stated", ["identity_unknown"]),
    # (Amicci's: its quote states no time at all, so its reasons are about times: still "times not confirmed")
    "amiccis": deal(venue(BAL, 600, 900, "Amicci's"),
                    "Happy hour Mon-Fri 3-6pm: $2 off beers, house wines, sangria by the glass and appetizers",
                    WD, "15:00", "18:00", "stated", ["days_not_in_quote", "hours_not_in_quote", "several_windows"]),
    "livs": deal(venue(BAL, 600, -500, "Liv's Tavern", "bar"), "Tuesday burgers and $5 drafts from 5pm to close, $10 burgers",
                 [1], "17:00", None, "confirmed", [], deal_type="special"),
}
for i in range(5):                            # more confirmed happy hours, on now, so a first page can hold 10
    HH[f"more{i}"] = deal(venue(BAL, 200 + 90 * i, 300, f"Bar {i}", "bar"), f"Happy hour Mon-Fri 4-7pm: ${3 + i} drafts",
                          WD, "16:00", "19:00", "confirmed", [])
# a Tuesday-only food special with no hours (HomeSlyce's $1 toppings; stored days [1], tier reasons about the hours)
TUE = deal(venue(BAL, 300, -900, "Topping Bar"), "$1 toppings on any build-your-own pizza", [1], None, None, "stated",
           ["hours_not_in_quote", "several_windows", "identity_multi_location"], deal_type="special",
           dayparts=("lunch", "dinner"), cats=("food",), basis=("hours_unstated", "time_limited"))
# Ridge Grill: "happy hour half-price menu (4:00-6:00pm)", days not listed; tier reason days_not_in_quote
RIDGE = deal(venue(BA, 300, 400, "Ridge Grill"), "Happy hour half-price menu 4-6pm", None, "16:00", "18:00", "stated",
             ["days_not_in_quote"], basis=("days_unstated", "time_limited"))
ONLY_LEADS = (39.3300, -76.6136)             # 5 km north of the Inner Harbor point: two leads, nothing confirmed
ONLY = [deal(venue(ONLY_LEADS, 100, 200, "Lead One"), "Happy hour Mon-Fri 3-6pm: eats $8-$10, drinks $5-$7", WD,
             "15:00", "18:00", "stated", ["multi_branch"]),
        deal(venue(ONLY_LEADS, -300, 100, "Lead Two", "bar"), "Mon-Fri 3-6pm happy hour: $3 16oz beer, $7 wine", WD,
             "15:00", "18:00", "stated", ["identity_unknown"])]


def _rows(r):
    return {d["id"]: d for d in r["deals"] + (r.get("nearest_local") or []) + (r.get("farther") or [])}


def _bal():
    return S.search(*BAL, when=BAL_AT, _now=BAL_AT, intent="happy hour near me now", limit=25)


def test_1_stated_rows_whose_page_lists_the_hours_say_them():
    r = _bal()
    assert r["location"]["local_time"].startswith("2026-12-15T17:30"), r["location"]
    rows = _rows(r)
    for k in ("hard_rock", "homeslyce", "rusty", "nola", "watershed"):
        w = rows[HH[k]]["when"]
        assert "times not confirmed" not in w["text"], (k, w)
        assert w["text"].startswith(("on now until", "ends in")), (k, w)
        # (2026-12-21, owner: plain wording) the page's days and hours, said plainly, with no instruction to check
        assert "Mon-Fri" in w["text"] and "check" not in w["text"] and "not confirmed" not in w["text"], (k, w)
        # still a lead: never a plain on_now status, but where its listed window stands is given
        assert w["status"] == "unconfirmed" and w["hedged"] and w["listed_status"] == "on_now" and w["window"] == "now", (k, w)
        assert rows[HH[k]]["tier"] == "stated"
    w = rows[HH["amiccis"]]["when"]               # its quote names no time: the hedge stays (with its days, fix 4)
    assert not PLAIN_BANNED.search(w["text"]) and "listed_status" not in w and w["status"] == "unconfirmed", w


def test_2_the_opening_line_never_denies_rows_on_by_their_listed_hours():
    # a point whose only happy hours are leads on now by their pages' listed hours (Baltimore's evening answer had
    # Hard Rock Cafe, a stated row, as its head)
    r = S.search(*ONLY_LEADS, when=BAL_AT, _now=BAL_AT, intent="happy hour near me now")
    say = r["say"]
    assert [d["tier"] for d in r["deals"]] == ["stated", "stated"], r["deals"]
    assert "No happy hour deal is confirmed on right now" not in say, say
    assert say.startswith("Only 2 happy hour deals found nearby: $3 16oz beer"), say
    assert "ends in 30 min, Mon-Fri 3-6pm" in say and not PLAIN_BANNED.search(say), say
    # the unit: a stated head on by its listing
    lead = {"id": "a", "tier": "stated", "rank_tier": 1, "title": "Eats $8-$10",
            "venue": {"name": "Hard Rock Cafe", "distance_m": 559},
            "when": {"text": "on now until 6pm, Mon-Fri 3-6pm",
                     "status": "unconfirmed", "listed_status": "on_now", "window": "now", "hedged": True}}
    raw = {"venue": {"amenity": "restaurant", "name": "Hard Rock Cafe"}, "title": "Eats $8-$10"}
    say = S._say([lead], [], {"a": raw}, {"status": "fresh", "searched_at": READ}, "Testville",
                 {"dayparts": ["happy_hour"], "daypart_source": "text"}, 1600, False, "America/New_York",
                 local_known=20, on_total=0)
    assert "Eats $8-$10 at Hard Rock Cafe (on now until 6pm, Mon-Fri 3-6pm" in say, say
    assert not say.startswith("No") and not PLAIN_BANNED.search(say), say
    # a row whose page gives no hours: shown first all the same, never called on
    off = {**lead, "when": {"text": "Tue, hours not listed", "status": "unconfirmed",
                            "window": "now", "hedged": True}}
    say = S._say([off], [], {"a": raw}, {"status": "fresh", "searched_at": READ}, "Testville",
                 {"dayparts": ["happy_hour"], "daypart_source": "text"}, 1600, False, "America/New_York",
                 local_known=20, on_total=0)
    assert "Hard Rock Cafe (Tue, hours not listed" in say and "on now" not in say and "on right now" not in say, say
    assert not say.startswith("No") and not PLAIN_BANNED.search(say), say


def test_3_ridge_grill_4_to_6pm_at_530pm_central_is_listed_for_now():
    r = S.search(*BA, when=AT, _now=AT, intent="happy hour near me now")
    assert r["location"]["tz"] == "America/Chicago" and r["location"]["local_time"].startswith("2026-12-15T17:30-06:00"), \
        r["location"]
    w = _rows(r)[RIDGE]["when"]
    assert w["window"] == "now", w
    assert "another time" not in w["text"] and w["text"] == "4-6pm, days not listed", w
    # the same row asked at 8pm CT: listed for another time
    late = AT + timedelta(hours=2, minutes=30)
    w = _rows(S.search(*BA, when=late, _now=late, intent="happy hour near me now"))[RIDGE]["when"]
    assert w["window"] == "other" and w["text"] == "4-6pm, days not listed", w


def test_4_day_limited_rows_name_their_days():
    r = S.search(*BAL, when=BAL_AT, _now=BAL_AT, intent="lunch special", limit=25)
    rows = _rows(r)
    w = rows[TUE]["when"]
    assert w["text"] == "Tue, hours not listed", w
    livs = _rows(_bal())[HH["livs"]]["when"]
    assert "Tue" in livs["text"], livs
    # every served row limited to some days names them in its when text
    for d in list(_rows(_bal()).values()) + list(rows.values()):
        days = con.execute("SELECT days FROM deals WHERE deal_id=?", (d["id"],)).fetchone()[0]
        if S.limited_days({"days": days}):
            assert S._DAY_NAMED.search(d["when"]["text"]), d["when"]
    # the unit
    assert S.name_days("times not confirmed; check before you go", {"days": [1]}) == \
        "Tue only; times not confirmed; check before you go"
    assert S.name_days("likely on now, from 5pm, end not listed", {"days": [1]}) == \
        "likely on now, from 5pm, end not listed, Tue only"
    assert S.name_days("on now until 11pm", {"days": [0, 1]}) == "on now until 11pm, Mon-Tue only"
    assert S.name_days("on now until 7pm", {"days": list(range(7))}) == "on now until 7pm"
    assert S.name_days("Thu 4-7pm", {"days": [3]}) == "Thu 4-7pm"
    assert S.name_days("4-6pm, days not listed; check before you go", {"days": None, "start_time": "16:00"}) == \
        "4-6pm, days not listed; check before you go"


def test_5_the_first_happy_hour_page_holds_10_when_10_exist():
    assert S.DEFAULT_LIMIT == 10
    r = S.search(*BAL, when=BAL_AT, _now=BAL_AT, intent="happy hour near me now")
    assert len(r["deals"]) == 10, len(r["deals"])
    assert r["next"]["limit"] == 10, r.get("next")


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
