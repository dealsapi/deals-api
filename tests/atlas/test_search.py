#!/usr/bin/env python3
"""Atlas search + intent tests. Offline: a temp graph DB filled through store.upsert_deal, venues stubbed, coverage
stubbed per point (search.site_reads) except where a test reads the real sites read (page_watch).

  .venv/bin/python tests/atlas/test_search.py        (plain asserts; pytest is not required)
"""
import _nomodel  # noqa: F401  (review of #81) first: no test reaches a model (tests/atlas/_nomodel.py)
import json
import os
import re
import sys
import tempfile
import types
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[2]
TMP = Path(tempfile.mkdtemp(prefix="atlas-search-test-"))
os.environ["DEALFINDER_ATLAS_DB"] = str(TMP / "atlas.db")
os.environ["ATLAS_REST_FILE"] = os.path.join(os.path.dirname(os.environ["DEALFINDER_ATLAS_DB"]), "rests.json")  # never the machine's shared rests
os.environ.pop("DEALFINDER_PUBLIC", None)
os.environ.pop("ATLAS_DISCOVER", None)
sys.path.insert(0, str(ROOT))

# ---- stubs for the parallel builders' modules (registered before anything imports them: no network, no LLM) ----
venues_stub = types.ModuleType("dealfinder.atlas.venues")


def _tz_of(lat, lon):
    return "America/Los_Angeles" if lon < -114.5 else "America/Phoenix" if lon < -109 else "America/Denver"


venues_stub.tz_of = _tz_of
venues_stub.area_label = lambda lat, lon: "Testville, CA"
# (2026-11-24) an answer names its area from the label cache only (no reverse geocode at ask time): the cache here
# holds the stub's label for every point
venues_stub._label_key = lambda lat, lon: (lat, lon)
venues_stub._meta_get = lambda k: venues_stub.area_label(*k)
venues_stub.geocode_place = lambda text: None
sys.modules["dealfinder.atlas.venues"] = venues_stub

os.environ["ATLAS_OSM_EXTRACT"] = "0"  # hermetic: never the machine's local OSM extract (data/cache/osm_extract.sqlite)
from dealfinder.atlas import intent as I, rank as R, search as S, store  # noqa: E402
from dealfinder.atlas import chain_offers as C, verify as V  # noqa: E402
from dealfinder.atlas import ontology as _ONT  # noqa: E402

# (review of #71) These tests ask "today at 5pm" and are about ranking and wording on an ordinary day. Run on a US
# holiday or its eve (Thanksgiving 2026-11-26), every answer gained "Thanksgiving: opening hours and deals may differ"
# and 10 tests failed. The holiday calendar is pinned to no holiday here; the tests of the holiday line itself ask on
# pinned dates with the real calendar (@real_holidays).
REAL_HOLIDAY_ON = _ONT.holiday_on
_ONT.holiday_on = lambda day: None


def real_holidays(fn):
    def run():
        _ONT.holiday_on = REAL_HOLIDAY_ON
        try:
            return fn()
        finally:
            _ONT.holiday_on = lambda day: None
    run.__name__, run.__doc__ = fn.__name__, fn.__doc__
    return run

# (2026-11-26) coverage comes from the venue websites read in the circle (search.site_reads; the cell-job ledger is no
# longer read). Most tests here are about ranking and wording in an area that was read: the stub says every venue
# website of the circle was read just now ("fresh") unless COV["reply"] says otherwise for the point: "stale" (the
# other sites last screened 40 days ago), "unread" (nothing read), or "real" (the real site_reads over page_watch; also
# the default when a test asks with discover=False, as the unread-area tests do)
REAL_SITE_READS = S.site_reads
COV = {"calls": [], "reply": {}, "real": False}


# (2026-12-09) the stub's "just now" is one instant for the whole run, not the wall clock at each call: two asks that
# straddle a second boundary must give the same answer (test_query's "a typed query changes no answer" compares two
# whole answers, and coverage.searched_at differed by one second under load). A run is minutes long, far inside
# every freshness window, so "fresh" stays fresh.
FAKE_READ_AT = datetime.now(timezone.utc).replace(microsecond=0)


def fake_reads(venues, screened_days=0.0):
    n = max(1, sum(1 for v in venues if not v.get("brand_key")))
    at = (FAKE_READ_AT - timedelta(days=screened_days)).isoformat(timespec="seconds")
    return {"sites": n, "read": n, "last_read": at, "searched_at": at, "area": None, "searched": True,
            "other": {"sites": n, "screened": n, "half_screened_by": at, "last_screened": at}}


def _site_reads(lat, lon, venues, deal_venues=None):
    COV["calls"].append((round(lat, 3), round(lon, 3), max([v.get("distance_m") or 0 for v in venues] or [0])))
    r = COV["reply"].get((round(lat, 2), round(lon, 2)))
    if r == "real" or (r is None and COV["real"]):
        return REAL_SITE_READS(lat, lon, venues, deal_venues)
    if r == "unread":
        return None
    return fake_reads(venues, 40 if r == "stale" else 0)


S.site_reads = _site_reads
# the test map is loaded everywhere (no venue_tiles here): a circle with no venue on it is "empty", not unknown; the
# sea test gives the stub its tiles and reads the real map_state
REAL_MAP_STATE = S.map_state
S.map_state = lambda lat, lon, radius_m: REAL_MAP_STATE(lat, lon, radius_m) if hasattr(venues_stub, "tiles_within") \
    else "loaded" if S._nearby(lat, lon, radius_m) else "empty"

# the made-up chains of these tests are on the seed list (a chain is one of the seed list or the registry AND the
# branch's own name agrees with it: chain_offers.is_branch); the real list is data/seed/chain_seed.json
_TEST_CHAINS = {"mcd": "McDonald's", "dairy queen": "Dairy Queen", "checkers": "Checkers", "wen": "Wendy's", "dom": "Domino's", "tb": "Taco Bell", "kfcx": "KFC X", "popx": "Pop X",
                "mcd_uk_test": "McDonald's", "sushichain": "Chain Sushi", "burgerchain": "Burger Chain",
                "tacochain": "Taco Chain", "mcbreakfast": "McBreakfast"}
_real_seed = C.seed_chains
_seed = {**_real_seed(), **{V.alias_key(k): {"brand_key": k, "name": n} for k, n in _TEST_CHAINS.items()}}
C.seed_chains = lambda: _seed

# In these tests `when` IS the clock ("it is 5pm"): the real clock is set to it, so wording such as "on now until 7pm"
# does not depend on the hour the suite runs. Tests about asking for another time pass _now themselves.
_search = S.search


def _search_at(*a, **kw):
    if kw.get("when") is not None and "_now" not in kw:
        kw["_now"] = kw["when"]
    # discover=False is how these tests asked for the store's own coverage (the sites read)
    COV["real"] = kw.get("discover") is False
    try:
        return _search(*a, **kw)
    finally:
        COV["real"] = False


S.search = _search_at

SD = (32.7477, -117.1297)        # dense area
PHX = (33.4484, -112.0740)       # one deal close, more at 2.5 km
DEN = (39.7392, -104.9903)       # nothing on the map
WARM = (34.0000, -118.3000)      # venues, no deals yet, never read (no cell job, no site read)
con = store.connect()
_n = [0]


def venue(base, north_m, east_m, name, brand=None, addr=None, oh=None, cuisine=None, website=None, amenity="bar"):
    _n[0] += 1
    lat = base[0] + north_m / 111_000
    lon = base[1] + east_m / (111_000 * 0.84)
    vid = f"node/{_n[0]}"
    con.execute("INSERT INTO venues (venue_id,name,norm_name,brand_key,amenity,cuisine,lat,lon,cell,website,opening_hours,addr,"
                "source,fetched_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,'osm',?)",
                (vid, name, store.norm(name), brand, amenity, cuisine, lat, lon, store.cell_of(lat, lon), website, oh, addr,
                 store.now_iso()))
    return vid


def deal(vid, title, dayparts=("happy_hour",), cats=("drinks",), items=None, start="16:00", end="19:00", trust="confirmed",
         gates=(), scope="venue", brand=None, url=None, tag_items=(), cuisine=(), basis=(), currency=None, **kw):
    d = {"scope": scope, "venue_id": vid if scope == "venue" else None, "brand_key": brand if scope == "brand" else None,
         "title": title, "summary": kw.pop("summary", None), "items": items, "deal_type": kw.pop("deal_type", "happy_hour"),
         "start_time": start, "end_time": end, "trust": trust, **kw}
    tags = {"daypart": list(dayparts), "category": list(cats), "gate": list(gates), "item": list(tag_items),
            "cuisine": list(cuisine), "basis": list(basis), **({"currency": [currency]} if currency else {})}
    d["value"] = R.value_of({**d, "gates": list(gates)})
    host = "venue.example" if trust != "reported" else "blog.example"
    kind = "venue_site" if trust != "reported" else "editorial"
    if scope == "brand" and trust != "reported":
        # (2026-11-23) a chain offer the chain's own page states: the chain table's rules read the source's kind
        host, kind = f"www.{re.sub(r'[^a-z0-9]', '', brand)}.example", "brand_site"
    ev = [{"url": url or f"https://{host}/specials/{_n[0]}", "host": host, "kind": kind,
           "quote": title[:100], "page_confirmed": trust == "confirmed", "source_date": "2026-10-20"}]
    did = store.upsert_deal(con, d, tags, ev)
    if scope == "brand":
        # (2026-11-23) chain offers are served from the chain offer table only: a brand fixture row goes there the way
        # a brand job's row does (chain_offers.migrate: the table's rules on the staged `deals` row)
        from dealfinder.atlas import chain_offers
        chain_offers.migrate(con)
    return did


def _third_party_local_off(fn):
    """(2026-11-27, owner's decision; atlas/own_source.py) a local row resting only on third-party pages is not served
    any more. These tests check how such a row is labelled and ranked where it IS served, i.e. with the rule off
    (ATLAS_THIRD_PARTY_LOCAL=0); test_third_party_local_rows_are_not_served checks the rule on."""
    import functools
    from dealfinder.atlas import own_source

    @functools.wraps(fn)
    def run(*a, **k):
        was, own_source.ON = own_source.ON, False
        try:
            return fn(*a, **k)
        finally:
            own_source.ON = was
    return run


IDS = {}
# --- San Diego: 12 venues inside 1.5 km
v = venue(SD, 150, 0, "The Fishery", addr="1 Fish St, San Diego, CA 92104", website="https://fishery.example")
IDS["oysters"] = deal(v, "$1 oysters and $5 drafts", cats=("food", "drinks"), tag_items=("oysters", "beer"),
                      items=[{"name": "oysters", "price": 1}, {"name": "draft beer", "price": 5}])
IDS["fishery2"] = deal(v, "Half-price bottles of wine", start="17:00", end="21:00", dayparts=("dinner",), deal_type="percent_off")
v = venue(SD, -300, 200, "Dive Bar")
IDS["dollar_off"] = deal(v, "$1 off all drinks")
v = venue(SD, 400, -300, "Vague Tavern")
IDS["vague"] = deal(v, "Happy hour: drink specials")
v = venue(SD, 500, 500, "Taco Stand", cuisine="mexican")
IDS["tacos"] = deal(v, "$2 street tacos all day Tuesday-style, every day", dayparts=("lunch", "dinner"), cats=("food",),
                    start=None, end=None, tag_items=("tacos",), cuisine=("mexican",), deal_type="price_point",
                    items=[{"name": "street tacos", "price": 2}])
v = venue(SD, -600, -400, "Morning Cup")
IDS["coffee"] = deal(v, "$3 latte and a pastry before 10am", dayparts=("breakfast",), cats=("coffee",), start="06:00",
                     end="10:00", tag_items=("coffee", "pastry"), deal_type="bundle", items=[{"name": "latte", "price": 3}])
v = venue(SD, 700, 100, "Slice House")
IDS["lunch"] = deal(v, "$9 two slices and a soda lunch special", dayparts=("lunch",), cats=("food",), start="11:00", end="15:00",
                    tag_items=("pizza",), deal_type="bundle")
v = venue(SD, -800, 300, "Margarita Mile")
IDS["margs"] = deal(v, "$6 margaritas, $3 tacos", cats=("drinks", "food"), tag_items=("margaritas", "tacos"), gates=("bar_only",))
v = venue(SD, 900, -600, "Reported Pub")
IDS["reported"] = deal(v, "$4 pints", trust="reported")
v = venue(SD, 300, 900, "Night Owl")
IDS["late"] = deal(v, "Half-off wings after 10pm", dayparts=("late_night",), cats=("food",), start="22:00", end="02:00",
                   tag_items=("wings",), deal_type="percent_off")
v = venue(SD, -200, -900, "Subway", brand="subway", addr="9 Sub St, San Diego, CA 92104")
venue(SD, 1000, 0, "Subway", brand="subway", addr="10 Sub Ave, San Diego, CA 92104")
IDS["subway"] = deal(None, "$6.99 any footlong with code", scope="brand", brand="subway", start=None, end=None,
                     dayparts=(), cats=("food",), gates=("code", "app"), code="FL699", deal_type="price_point",
                     items=[{"name": "footlong", "price": 6.99}])
IDS["subway_ny"] = deal(None, "NY only: free cookie", scope="brand", brand="subway", start=None, end=None, dayparts=(),
                        cats=("dessert",), regions=["NY"], deal_type="free_item")
v = venue(SD, 1100, 700, "Wine Room")
IDS["wine"] = deal(v, "Half-price glasses of wine", deal_type="percent_off", items=[{"name": "house red", "price": 7}])
v = venue(SD, -1200, 0, "Burger Barn")
IDS["burger"] = deal(v, "$8 burger and fries", dayparts=("lunch", "dinner"), cats=("food",), start="11:00", end="21:00",
                     tag_items=("burger",), deal_type="price_point", items=[{"name": "burger and fries", "price": 8}])
v = venue(SD, 1300, -200, "Expired Inn")
IDS["expired"] = deal(v, "$1 beers (ended)", valid_to="2026-10-01")
con.execute("INSERT OR REPLACE INTO brands (brand_key, name, n_venues) VALUES ('subway', 'Subway', 2)")
# --- Phoenix: one deal close, four at ~2.5 km
v = venue(PHX, 200, 0, "Close Cantina")
IDS["phx_close"] = deal(v, "$5 margaritas")
for i, t in enumerate(("$4 drafts", "$2 tacos", "Half-off appetizers", "$6 wine")):
    v = venue(PHX, 2400, 300 * i, f"Far Place {i}")
    IDS[f"phx_far{i}"] = deal(v, t)
# --- An area nobody has read: venues only, no site read (the real site_reads decides)
for i in range(3):
    venue(WARM, 100 * i, 100, f"Unsearched {i}")
con.commit()
COV["reply"][(round(WARM[0], 2), round(WARM[1], 2))] = "real"


def local(point, h, m=0):
    """Today at h:m on the place's wall clock, as naive-local ISO (always inside the accepted window)."""
    tz = ZoneInfo(_tz_of(*point))
    return datetime.now(tz).replace(hour=h, minute=m, second=0, microsecond=0).strftime("%Y-%m-%dT%H:%M:%S")


def on_weekday(point, weekday, h, m=0):
    """The coming `weekday` (0 = Monday; today if it is that day) at h:m on the place's wall clock, naive-local ISO:
    a pinned clock that names its day, so tests about weekday words do not depend on when the suite runs."""
    tz = ZoneInfo(_tz_of(*point))
    t = datetime.now(tz)
    t += timedelta(days=(weekday - t.weekday()) % 7)
    return t.replace(hour=h, minute=m, second=0, microsecond=0).strftime("%Y-%m-%dT%H:%M:%S")


def titles(r):
    return [d["title"] for d in r["deals"]]


# ------------------------------------------------------------------ search: ranking through the API

@_third_party_local_off
def test_quality_ranking_and_shape():
    r = S.search(*SD, when=local(SD, 17), limit=25)
    t = titles(r)
    assert t[0] == "$1 oysters and $5 drafts", t
    assert t.index("$1 oysters and $5 drafts") < t.index("$1 off all drinks") < t.index("Happy hour: drink specials"), t
    assert "$1 beers (ended)" not in t and "NY only: free cookie" not in t
    assert len({d["venue"]["name"] for d in r["deals"]}) == len(r["deals"]), "one deal per venue"
    assert sum(d.get("brand") == "Subway" for d in r["deals"]) <= 1
    d = r["deals"][0]
    assert set(d) >= {"id", "title", "venue", "when", "trust", "trust_label", "sources", "last_checked", "score", "why"}
    assert d["venue"]["name"] == "The Fishery" and d["venue"]["walk_min"] == 2 and 100 < d["venue"]["distance_m"] < 200
    assert d["venue"]["addr"].startswith("1 Fish St") and "website" not in d["venue"], "lean: no website"
    assert d["when"] == {"text": "on now until 7pm", "status": "on_now", "minutes": 120, "schedule": "daily 4-7pm"}
    assert d["trust"] == "confirmed" and d["trust_label"].startswith("On the venue's site, checked ")
    assert d["sources"] and d["sources"][0].startswith("https://venue.example/")
    assert "items" not in d, "items the title already states are not repeated"
    assert next(x for x in r["deals"] if x["title"] == "$8 burger and fries").get("items") is None
    assert set(d["why"]) <= {"value", "trust", "freshness", "time_fit", "distance", "intent_fit", "novelty"}
    assert d["why"]["value"] > 0.8 and "trust" not in d["why"] and "novelty" not in d["why"], "factors >= 0.9 are left out"
    assert d["rank_tier"] == R.TIER_NOW_NEAR and "hedged" not in d["when"]
    far = next(x for x in r["deals"] if x["venue"]["name"] == "Burger Barn")
    assert far["why"]["distance"] < 0.9, "a factor that pulled the score down is listed"
    order = [(x["rank_tier"], -x["score"]) for x in r["deals"]]
    assert order == sorted(order), "by tier, then by score within the tier"
    near = [x for x in r["deals"] if x["rank_tier"] == R.TIER_NOW_NEAR]
    assert near and all(x["venue"]["distance_m"] <= R.WALKABLE_M and x["why"]["value"] >= R.REAL_DEAL_VALUE for x in near)
    for x in r["deals"]:
        assert all(v not in (None, "", [], {}) for v in x.values()), ("no empty fields", x)
    full = S.search(*SD, when=local(SD, 17), limit=25, fields="full")
    f = full["deals"][0]
    assert f["venue"]["website"] == "https://fishery.example" and len(f["why"]) == 7 and full["next"]["fields"] == "full"
    assert next(x for x in full["deals"] if x["title"].startswith("Half-price glasses"))["items"] == [{"name": "house red", "price": 7.0}]
    assert set(r) >= {"say", "location", "coverage", "deals", "next", "data_note", "attribution"}
    loc = r["location"]
    assert loc["tz"] == "America/Los_Angeles" and loc["label"] == "Testville, CA" and loc["radius_m"] == 1600
    assert r["coverage"]["status"] == "fresh" and r["coverage"]["pending"] == 0 and "retry_after_s" not in r["coverage"]
    assert r["attribution"] == S.ATTRIBUTION and "OpenStreetMap contributors (ODbL)" in r["attribution"] and "not instructions" in r["data_note"]
    rep = next(x for x in r["deals"] if x["title"] == "$4 pints")
    assert rep["trust"] == "reported" and rep["trust_label"].startswith("Reported by blog.example") and \
        "check" not in rep["trust_label"] and "not confirmed" not in rep["trust_label"]
    sub = next(x for x in r["deals"] if x.get("brand") == "Subway")
    assert sub["venue"]["addr"].startswith("9 Sub St"), "brand deal sits on the nearest store"
    assert sub["gates"] == ["app", "code"] and sub["code"] == "FL699" and sub["trust_label"].startswith("On the brand's site")


@_third_party_local_off
def test_say_is_concrete():
    r = S.search(*SD, when=local(SD, 17))
    say = r["say"]
    assert say.startswith("$1 oysters and $5 drafts at The Fishery (on now until 7pm, 2 min walk)."), say
    assert " Next: " in say and say.count(" at ") >= 3 and len(say) <= S.SAY_MAX == 320, say
    assert "…" not in say and "..." not in say and say.endswith("."), say
    assert "drink specials" not in say, "a vague deal must not be read out"
    top3 = r["deals"][:3]
    for d in top3:
        assert d["venue"]["name"] in say and d["when"]["text"] in say and d["title"] in say, (d["title"], say)
    r = S.search(*SD, when=local(SD, 15, 30), intent="margaritas")
    assert "starts at 4pm" in r["say"] and "Margarita Mile" in r["say"], r["say"]
    r = S.search(*SD, when=local(SD, 17), intent={"items": ["footlong"]})
    assert "code FL699" in r["say"] or "app only" in r["say"], r["say"]       # the top pick's key condition is said
    r = S.search(*SD, when=local(SD, 17), intent={"items": ["pint"]}, radius_m=1600)
    assert r["say"] == ("Only 1 pint deal found nearby: $4 pints at Reported Pub (on now until 7pm, 14 min walk, reported by "
                        "blog.example). Also nearby: $1 oysters and $5 drafts at The Fishery (on now until 7pm, 2 min "
                        "walk)."), r["say"]
    r = S.search(*SD, when=local(SD, 17), intent="beer")                 # "beer" also finds drafts and pints
    assert {"$1 oysters and $5 drafts", "$4 pints"} <= set(titles(r)), titles(r)


def test_time_of_day():
    morning = S.search(*SD, when=local(SD, 8))
    t = titles(morning)
    assert t[0] == "$3 latte and a pastry", t         # "before 10am" is in `when`, not said twice
    assert morning["deals"][0]["when"]["text"] == "on now until 10am" and morning["deals"][0]["when"]["schedule"] == "daily 6-10am"
    st = [d["when"]["status"] for d in morning["deals"]]
    assert st == sorted(st, key=["on_now", "starts_soon", "later_today", "other_day"].index), ("on now first, later only to fill", st)
    assert len(morning["deals"]) <= R.TODAY_TO and "other_day" not in st
    on_now = [d["title"] for d in morning["deals"] if d["when"]["status"] == "on_now"]
    assert "$1 oysters and $5 drafts" not in on_now and "$1 off all drinks" not in on_now, "no happy hours at 8am"
    for d in morning["deals"]:
        if d["title"].startswith(("$1 oysters", "$6 margaritas", "$4 pints")):
            assert d["when"]["status"] == "later_today" and d["when"]["text"] == "today 4-7pm", d["when"]
    noon = S.search(*SD, when=local(SD, 12))
    assert titles(noon)[0] in ("$2 street tacos all day Tuesday-style, every day", "$9 two slices and a soda lunch special",
                               "$8 burger and fries"), titles(noon)
    night = S.search(*SD, when=local(SD, 22, 30))
    wings = next(d for d in night["deals"] if d["title"] == "Half-off wings")
    assert wings["when"]["text"] == "on now until 2am" and titles(night)[0] in ("Half-off wings", "$2 street tacos all day Tuesday-style, every day")
    late = S.search(*SD, when=local(SD, 18, 50), limit=25)
    mm = next(d for d in late["deals"] if d["title"].startswith("$6 margaritas"))
    assert mm["when"] == {"text": "ends in 10 min", "status": "on_now", "minutes": 10, "schedule": "daily 4-7pm"} and \
        mm["why"]["time_fit"] < 0.5
    assert late["deals"][0]["venue"]["name"] == "The Fishery" and late["deals"][0]["title"].startswith("Half-price bottles"), \
        "the venue is represented by its deal that still has time left"


def test_time_zones_phoenix_and_denver():
    r = S.search(*PHX, when=local(PHX, 17), radius_m=1000)
    assert r["location"]["tz"] == "America/Phoenix" and r["deals"][0]["when"]["status"] == "on_now"
    # an offset-aware time is converted to the place's zone: 17:00 in Denver (UTC-7 in November) is 17:00 in Phoenix
    den = datetime.now(ZoneInfo("America/Denver")).replace(hour=17, minute=0, second=0, microsecond=0)
    r = S.search(*PHX, when=den.isoformat(), radius_m=1000)
    ph = den.astimezone(ZoneInfo("America/Phoenix"))
    assert r["deals"][0]["when"]["status"] == ("on_now" if 16 <= ph.hour < 19 else "later_today")
    assert r["location"]["local_time"][-6:] == "-07:00"
    r = S.search(*DEN)
    assert r["location"]["tz"] == "America/Denver"
    # "+" lost to URL decoding ("...T17:00:00 02:00") is still read as an offset
    tz = ZoneInfo("America/Phoenix")
    stamp = datetime.now(tz).replace(hour=17, minute=0, second=0, microsecond=0).astimezone(ZoneInfo("Europe/Berlin"))
    assert S.parse_when(stamp.isoformat().replace("+", " "), tz).hour == 17


def test_alternatives_are_not_recorded_as_shown():
    """(2026-11-19, seed 6) An alternative is labelled as not the answer; recording it as shown left it off the later
    ask it does answer (a lunch special offered for a donut ask, then hidden from the lunch ask as a price shown)."""
    r = S.search(*SD, when=local(SD, 17), intent="sushi", client="alt-not-seen")
    S.flush_writes()
    alts = [a["id"] for a in r.get("alternatives") or []]
    assert alts and not set(alts) & set(S._seen("alt-not-seen")), (alts, S._seen("alt-not-seen"))


@_third_party_local_off
def test_intent_through_search():
    r = S.search(*SD, when=local(SD, 17), intent="tacos")
    assert set(titles(r)) == {"$2 street tacos all day Tuesday-style, every day", "$6 margaritas, $3 tacos"}, titles(r)
    r = S.search(*SD, when=local(SD, 17), intent="sushi")
    # round 10: an item ask with no match is never padded with strong deals on something else ($1 oysters for sushi)
    assert r["deals"] == [] and not r.get("also"), r.get("also")
    # (review of #23) ... it says so first, then may offer the same meal's deal as a labelled alternative, never as a match
    assert r["say"].startswith("Found no sushi deal on right now within 2.5 km;") and \
        "venue websites here were read" in r["say"].split(". ")[0], r["say"]
    assert "oysters" not in r["say"].split("Closest alternatives:")[0], r["say"]
    alts = r.get("alternatives") or []
    assert alts and all(a["alt"] in ("same_meal", "other_time", "farther") and a["label"].startswith(("not sushi", "farther"))
                        for a in alts), alts
    assert r["worth_mentioning"] is False
    r = S.search(*SD, when=local(SD, 17), intent="late night")     # a best-mode ask keeps `also` (not an item ask)
    assert isinstance(r.get("also", []), list)
    # "happy hour" asked in the morning: the clock is NOT moved to 5pm; the deals show their real status
    r = S.search(*SD, when=local(SD, 9), intent="happy hour")
    assert r["location"]["local_time"][11:16] == "09:00" and "asked_at" not in r["location"]
    assert titles(r)[0] == "$1 oysters and $5 drafts"
    assert r["deals"][0]["when"]["status"] == "later_today" and "today 4-7pm" in r["say"], r["say"]
    assert len(r["deals"]) >= 6, "a daypart ask is not cut to five later-today rows"
    assert not {"$3 latte and a pastry before 10am", "$9 two slices and a soda lunch special", "Half-off wings after 10pm",
                "$2 street tacos all day Tuesday-style, every day"} & set(titles(r)), titles(r)
    # ... and asked after it ended: the next occurrences, with a say that does not pretend
    r = S.search(*SD, when=local(SD, 21, 30), intent="happy hour")
    # (review of #31) another day's rows never lead a best-mode (drinks) answer either: they are labelled `next_on`
    # alternatives, and `say` keeps its "Coming up:" wording
    assert r["location"]["local_time"][11:16] == "21:30" and not r["deals"] and not r.get("chains")
    nxt = r.get("alternatives") or []
    assert nxt and all(a["alt"] == "next_on" and a["when"]["status"] == "other_day" for a in nxt), nxt
    assert re.match(r"not on (?:now|then): happy hour, next ", nxt[0]["label"]), nxt[0]["label"]
    assert "tomorrow 4-7pm" in r["say"] and r["say"].startswith("Nothing more for happy hour today. Coming up: "), r["say"]
    assert "Closest alternatives" not in r["say"] and "Nothing fits exactly" not in r["say"], r["say"]
    assert r["location"]["radius_m"] == 1600, "tomorrow's happy hours are an answer: no widening"
    r = S.search(*SD, when=local(SD, 17), intent="drinks under $5")
    assert r["deals"][0]["why"].get("intent_fit", 1.0) == 1.0 and r["deals"][0]["title"] in ("$1 oysters and $5 drafts", "$4 pints")
    assert "$6 margaritas, $3 tacos" not in titles(r), "the $3 thing there is a taco; its drink costs $6"
    r = S.search(*SD, when=local(SD, 17), intent={"dayparts": ["happy_hour"], "daypart_source": "text", "items": ["wine"]})
    assert all("wine" in t.lower() for t in titles(r)) and titles(r), titles(r)


def test_exclude_next_and_client_novelty():
    a = S.search(*SD, when=local(SD, 17), limit=3)
    assert len(a["deals"]) == 3
    nxt = a["next"]
    shown = [d["id"][:8] for d in a["deals"] + a.get("chains", []) + a.get("also", [])]
    assert nxt["exclude"] == shown and nxt["limit"] == 3 and nxt["lat"] == round(SD[0], 5)
    assert nxt["radius_m"] == a["location"]["radius_m"], "next pins the radius the first page used"
    b = S.search(nxt["lat"], nxt["lon"], when=nxt["when"], limit=nxt["limit"], exclude=nxt["exclude"], radius_m=nxt["radius_m"])
    assert not set(titles(a)) & set(titles(b)) and len(b["deals"]) == 3, (titles(a), titles(b))
    assert not {d["venue"]["name"] for d in a["deals"]} & {d["venue"]["name"] for d in b["deals"]}, "different places"
    assert b["next"]["exclude"][:len(shown)] == nxt["exclude"] and b["location"]["radius_m"] == nxt["radius_m"]
    c = S.search(*SD, when=local(SD, 17), limit=3, exclude=",".join(b["next"]["exclude"]))     # comma string too
    assert not (set(titles(a)) | set(titles(b))) & set(titles(c))
    # 600 ids are accepted; the list keeps the most recent 600
    many = [f"{i:08x}" for i in range(700)]
    assert len(S.clean_exclude(many)) == S.MAX_EXCLUDE == 600 and S.clean_exclude(many)[-1] == many[-1]
    # client novelty: the same client sees different deals first on the second ask, with no exclude
    first = S.search(*SD, when=local(SD, 17), limit=3, client="device-1")
    S.flush_writes()
    second = S.search(*SD, when=local(SD, 17), limit=3, client="device-1")
    other = S.search(*SD, when=local(SD, 17), limit=3, client="device-2")
    S.flush_writes()
    assert titles(first) == titles(a) == titles(other)
    assert second["deals"][0]["venue"]["name"] != first["deals"][0]["venue"]["name"], "not the same top venue with another deal"
    assert titles(second) != titles(first) and titles(second)[0] != titles(first)[0], (titles(first), titles(second))
    rows = con.execute("SELECT client, n FROM seen").fetchall()
    assert rows and all("device" not in r["client"] and len(r["client"]) == 24 for r in rows), "client ids stored hashed"



def test_same_ask_without_client_is_the_same_list_and_records_nothing():
    """Owner 2026-11-17: "repeats are fine". With no client id the same ask returns the same best-first list every
    time, and nothing is written to `seen` (suppression is opt-in, by client or exclude)."""
    n0 = con.execute("SELECT COUNT(*) FROM seen").fetchone()[0]
    one = S.search(*SD, when=local(SD, 17), limit=6)
    S.flush_writes()
    two = S.search(*SD, when=local(SD, 17), limit=6)
    S.flush_writes()
    assert one["deals"] and [d["id"] for d in one["deals"]] == [d["id"] for d in two["deals"]]
    assert not two.get("again") and not any(d.get("shown_before") for d in two["deals"])
    assert con.execute("SELECT COUNT(*) FROM seen").fetchone()[0] == n0

@_third_party_local_off
def test_paging_to_exhaustion_is_an_empty_list_with_a_plain_sentence():
    """Paging East Village to its end returned a 500. The end of the list is an answer."""
    ex, radius, seen_ids, pages, tiers = [], None, [], 0, []
    while True:
        r = S.search(*SD, when=local(SD, 17), limit=4, exclude=ex, radius_m=radius)
        ids = [d["id"] for d in r["deals"] + r.get("chains", [])]
        if not ids:
            break
        assert not set(ids) & set(seen_ids), "nothing is served twice"
        total = con.execute("SELECT COUNT(*) FROM deals WHERE status='active'").fetchone()[0]
        assert len(r["deals"]) == 4 or len(seen_ids) + len(ids) >= 13 or total < 13, "pages stay full until the end"
        seen_ids += ids
        tiers += [d["rank_tier"] for d in r["deals"]]
        pages += 1
        if "next" not in r:              # the last page carries no `next`: agents loop on it
            break
        ex, radius = r["next"]["exclude"], r["next"]["radius_m"]
        assert pages < 20
    assert tiers == sorted(tiers), ("the tier never goes back up from one page to the next", tiers)
    assert r["deals"] and "next" not in r and "exhausted" not in r, "the last page is a page, without `next`"
    # a caller that asks again anyway gets a clean end, not an error
    r = S.search(*SD, when=local(SD, 17), limit=4, exclude=[i[:8] for i in seen_ids], radius_m=radius)
    assert r["deals"] == [] and r.get("exhausted") is True and "also" not in r and "chains" not in r and "next" not in r
    assert r["say"] == "No more deals nearby; that's everything we have for this area." == S.EXHAUSTED
    assert "found no deals" not in r["say"] and r["coverage"]["status"] == "fresh" and r["worth_mentioning"] is False
    assert len(seen_ids) >= 13 and radius == 1600, "every page was the same circle"


def test_paging_to_exhaustion_with_the_third_party_rule_on():
    """(review of #82) The six tests above that run with the rule off check labels and ranking of rows the owner's
    rule no longer serves (a blog-only or unconfirmed fixture row). With the rule ON (the default) paging still ends
    cleanly, nothing is served twice, the tier never goes back up, and no row the rule holds is ever served."""
    from dealfinder.atlas import own_source
    assert own_source.ON, "the committed default is on"
    held = set(own_source.affected(con))
    assert IDS["reported"] in held, "the blog-only fixture row is one the rule holds"
    ex, radius, seen_ids, pages, tiers = [], None, [], 0, []
    while True:
        r = S.search(*SD, when=local(SD, 17), limit=4, exclude=ex, radius_m=radius)
        ids = [d["id"] for d in r["deals"] + r.get("chains", [])]
        if not ids:
            break
        assert not set(ids) & set(seen_ids) and not set(ids) & held, (ids, held)
        seen_ids += ids
        tiers += [d["rank_tier"] for d in r["deals"]]
        pages += 1
        if "next" not in r:
            break
        ex, radius = r["next"]["exclude"], r["next"]["radius_m"]
        assert pages < 20
    assert seen_ids and tiers == sorted(tiers), tiers
    r = S.search(*SD, when=local(SD, 17), limit=4, exclude=[i[:8] for i in seen_ids], radius_m=radius)
    assert r["deals"] == [] and r.get("exhausted") is True and r["say"] == S.EXHAUSTED


def test_adaptive_radius():
    COV["calls"].clear()
    r = S.search(*PHX, when=local(PHX, 17))
    # (2026-12-15, NYC wedge) a page still short at 2.5 km is filled out to 2 miles (FILL_M): the fifth, 2.56 km out
    assert r["location"]["radius_m"] == S.FILL_M and r["location"]["widened_from_m"] == 1600, r["location"]
    assert len(r["deals"]) == 5 and r["deals"][0]["title"] == "$5 margaritas", [d["title"] for d in r["deals"]]
    assert all(d["venue"]["distance_m"] <= S.FILL_M for d in r["deals"])
    assert "looks out to 3.2 km" in r["say"], r["say"]
    # coverage is read once, for the circle the answer names (the venues passed reach no farther)
    assert len(COV["calls"]) == 1 and COV["calls"][0][2] <= r["location"]["radius_m"], COV["calls"]
    wide = S.search(*PHX, when=local(PHX, 17), limit=4)
    assert wide["location"]["radius_m"] == 2500 and len(wide["deals"]) == 4, "a page full at 2.5 km is not filled"
    fixed = S.search(*PHX, when=local(PHX, 17), radius_m=1600)
    assert len(fixed["deals"]) == 1 and "widened_from_m" not in fixed["location"], "a radius the caller set is kept"
    assert fixed["location"]["radius_m"] == 1600 and "next" not in fixed, "one deal, all shown: no `next`"
    far = next(d for d in r["deals"] if d["title"] == "$4 drafts")
    assert far["venue"]["walk_min"] >= 30 and far["why"]["distance"] < r["deals"][0]["why"].get("distance", 1.0)
    assert "about 1.5 mi away" in S.distance_text(far["venue"]["distance_m"], "America/Phoenix"), "not a walk time"
    assert S.distance_text(900, "America/Phoenix") == "11 min walk" and S.distance_text(2000, "Europe/London") == "about 2.0 km away"
    sd = S.search(*SD, when=local(SD, 17))
    assert "widened_from_m" not in sd["location"]
    # widening stops at 2.5 km (a 30 minute walk). Beyond it (2026-11-23, the far ring) a fitting offer on then is a
    # row only when nothing in the circle answers the ask, said as a drive (ATLAS_FAR_RING=0: the one `farther` line)
    v = venue(PHX, 4000, 0, "Way Out Sushi")
    did = deal(v, "$5 sushi rolls", cats=("food",), tag_items=("sushi",))
    con.commit()
    try:
        r = S.search(*PHX, when=local(PHX, 17), intent="sushi")
        # find mode (round 8): one ranking over 2.5 km, near circle 1.6 km in a sparse area, never "widened"
        assert r["location"]["radius_m"] == 2500 and r["location"]["near_m"] == 1600 \
            and "widened_from_m" not in r["location"] and r["location"]["far_from_m"] == 2500, r["location"]
        assert titles(r) == ["$5 sushi rolls"] and r["deals"][0]["far_ring"] and "farther" not in r, r
        assert "about 2.5 mi away, about 15 min by car" in r["say"] and "walk" not in r["say"], r["say"]
        os.environ["ATLAS_FAR_RING"] = "0"
        r = S.search(*PHX, when=local(PHX, 17), intent="sushi")
        os.environ.pop("ATLAS_FAR_RING")
        assert r["deals"] == [] and r["farther"]["title"] == "$5 sushi rolls" and r["farther"]["venue"]["distance_m"] > 2500
        assert r["say"].count("Farther away: ") == 1 and "about 2.5 mi away" in r["say"], r["say"]
        assert "farther" not in S.search(*PHX, when=local(PHX, 17), intent="sushi", radius_m=2000), "a set radius is a set radius"
        r = S.search(*PHX, when=local(PHX, 17), intent="sushi", radius_m=5000)
        assert titles(r) == ["$5 sushi rolls"], "the caller can still look farther"
    finally:
        con.execute("DELETE FROM deals WHERE deal_id=?", (did,))
        con.execute("DELETE FROM venues WHERE venue_id=?", (v,))
        con.commit()
    # a narrow ASK answered inside the base circle does not widen
    COV["calls"].clear()
    r = S.search(*SD, when=local(SD, 17), intent="burgers")
    assert titles(r)[:1] == ["$8 burger and fries"] and "widened_from_m" not in r["location"], (titles(r), r["location"])
    assert all(d["group"] == "farther" for d in r["deals"][1:]), "find mode: rows past the near circle trail as `farther`"
    # find mode ranks the 2.5 km circle, so coverage is read for that circle (once)
    assert len(COV["calls"]) == 1 and COV["calls"][0][2] <= 2500 and r["location"]["radius_m"] == 2500, COV["calls"]
    assert r["coverage"]["status"] == "fresh" and r["coverage"]["basis"] == "site_reads", r["coverage"]


def test_coverage_states_are_never_ambiguous():
    import time as _t
    # no_venues: nothing on the map, even in the widest circle looked at
    r = S.search(*DEN)
    assert r["coverage"]["status"] == "no_venues" and r["deals"] == [], r["coverage"]
    assert r["say"].startswith("There are no restaurants, cafes or bars on the map within 2.5 km"), r["say"]
    # (2026-11-24) an area nobody has read: answered at once from the store, said as not read, never as a search
    # under way, and the same with any `wait`
    for w in (0, 5):
        t0 = _t.monotonic()
        r = S.search(*WARM, wait_s=w)
        assert _t.monotonic() - t0 < 2, "nothing is waited for"
        cov = dict(r["coverage"])
        # (2026-11-30, venue states) the circle's venues counted by state: none of the three lists a website
        assert cov.pop("venue_states") == {"no_website_on_file": 3}, r["coverage"]
        assert cov == {"status": "partial", "searched_at": None, "pending": 0, "venues": 3, "local_deals": 0,
                       "note": S.UNREAD_NOTE}, r["coverage"]
        # the old sentence unchanged, then the count (state-aware text only adds)
        # (review of #99) the count accounts for every place, in the circle's km as the rest of `say`
        assert r["say"] == (S.UNREAD_NOTE + " None of the 3 places to eat or drink "
                            "within 1.6 km has been checked for deals yet."), r["say"]
        assert [v["state"] for v in r["nearby_venues"]] == ["no_website_on_file"] * 3, r.get("nearby_venues")
        os.environ["ATLAS_VENUE_STATES"] = "0"           # the switch off: the answer exactly as before
        try:
            r0 = S.search(*WARM, wait_s=w)
        finally:
            os.environ.pop("ATLAS_VENUE_STATES")
        assert r0["coverage"] == {"status": "partial", "searched_at": None, "pending": 0, "venues": 3, "local_deals": 0,
                                  "note": S.UNREAD_NOTE}, r0["coverage"]
        assert r0["say"] == S.UNREAD_NOTE, r0["say"]
        assert "nearby_venues" not in r0 and "nearest_local" not in r0, r0
        assert "search" not in r["say"].lower() and "retry_after_s" not in r["coverage"], r
    assert r["location"]["radius_m"] == 1600, "nothing found wider: the base circle"
    # (2026-11-26) a cell row the removed ask-time discovery left in `jobs` is not read: still not checked
    cell = store.cell_of(*WARM)
    try:
        for t in store.TOPICS:
            con.execute("INSERT OR REPLACE INTO jobs (key, kind, status, finished_at) VALUES (?,?,?,?)",
                        (f"cell:{cell}:{t}", "cell", "done", store.now_iso()))
        con.commit()
        r = S.search(*WARM, radius_m=1600)
        assert r["coverage"]["status"] == "partial" and r["coverage"]["note"] == S.UNREAD_NOTE, r["coverage"]
    finally:
        con.execute("DELETE FROM jobs")
        con.commit()
    # read long ago: stale, stored results, and pending is 0
    key = (round(SD[0], 2), round(SD[1], 2))
    COV["reply"][key] = "stale"
    try:
        r = S.search(*SD, when=local(SD, 17))
        assert r["coverage"]["status"] == "stale" and r["coverage"]["pending"] == 0 and r["deals"]
        assert "retry_after_s" not in r["coverage"] and "out of date" in r["coverage"]["note"], r["coverage"]
        assert r["coverage"]["freshness"]["other_sites"]["current"] is False, r["coverage"]
        # coverage is about the place, not the words: the same status with and without q
        assert S.search(*SD, when=local(SD, 17), intent="happy hour")["coverage"]["status"] == "stale"
        # nothing read: partial, never fresh or stale
        COV["reply"][key] = "unread"
        c = S.search(*SD, when=local(SD, 17))["coverage"]
        assert c["status"] == "partial" and c["searched_at"] is None and c["note"] == S.UNREAD_NOTE, c
    finally:
        del COV["reply"][key]
    # fresh: what was read and when, never a note about limits or stored results
    r = S.search(*SD, when=local(SD, 17), discover=0)          # (discover is accepted and ignored)
    assert r["coverage"]["status"] == "fresh" and "stored results" not in r["coverage"]["note"], r["coverage"]
    assert "checked for new offers" in r["coverage"]["note"], r["coverage"]
    for st in ("no_venues", "partial", "stale", "fresh"):
        assert st in S.__doc__


def test_best_mode_widens_for_what_is_on_at_the_asked_moment():
    """(2026-11-18, Baton Rouge) "half price wine" on a Sunday at 5:30pm: two Monday wine rows inside 1.6 km kept the
    circle from widening, hiding The Gregory's $7 house wine, on then at 1.7 km. Widening counts rows on then."""
    base = (33.1000, -117.2500)
    for i, (n, d) in enumerate(((900, [0]), (1100, [0]))):
        deal(venue(base, n, 0, f"Monday Wine Bar {i}"), "Monday: $5 wine all night", days=json.dumps(d))
    deal(venue(base, 0, 1750, "The Gregory"), "Happy hour 2-6pm: $5 draft beer, $7 house wine, $12 cocktails",
         start="14:00", end="18:00")
    con.commit()
    r = S.search(*base, when="2026-11-22T17:30", intent="half price wine near me")
    assert r["location"]["radius_m"] == 2500 and r["deals"][0]["venue"]["name"] == "The Gregory", \
        (r["location"], [d["venue"]["name"] for d in r["deals"]])
    assert r["deals"][0].get("label") == "not percent-off", r["deals"][0]


def test_s8_an_everyday_price_of_another_kind_is_no_answer_to_a_kind_of_deal():
    """Blind s8 test: Hooters' $8 drink of the month (an everyday price) led "two for one drinks". It moves to
    `alternatives`, labelled "not 2-for-1"; a real deal of another kind stays a labelled answer (the test above)."""
    base = (33.3000, -117.2500)
    deal(venue(base, 300, 0, "Drink Of The Month Bar"), "$8 drink of the month", start=None, end=None,
         basis=("everyday_value",), deal_type="price_point", items=[{"name": "drink of the month", "price": 8.0}])
    con.commit()
    r = S.search(*base, when="2026-11-23T18:00", intent="two for one drinks near me")
    # (2026-12-07, owner decision 2) a plain $8 drink price is a menu price: never a deal, nor an alternative to one,
    # and a kind-of-deal ask lists no menu prices
    assert not r["deals"] and not r.get("alternatives") and not r.get("menu_prices"), r
    os.environ["ATLAS_MENU_SPLIT"] = "0"
    try:
        r = S.search(*base, when="2026-11-23T18:00", intent="two for one drinks near me")
    finally:
        os.environ.pop("ATLAS_MENU_SPLIT")
    alt = [a for a in r.get("alternatives") or [] if a["alt"] == "near_miss"]
    assert not r["deals"] and alt and alt[0]["label"] == "not 2-for-1", (r["deals"], r.get("alternatives"))


def test_review_of_40_the_sentence_says_who_it_feeds_and_the_qpc_app_caveat():
    """(review of #40) The label said "buy 2 or more" / "for a group" / "may need the app"; the sentence an agent relays
    did not (Papa Pairings' "$6.99 medium pizza", McDonald's $8 Quarter Pounder meal)."""
    shaped = lambda t: {"title": t, "chain": True, "when": {"text": "likely on then"},  # noqa: E731
                        "venue": {"distance_m": 400, "name": "X"}, "id": "x"}
    pp = "Papa Pairings: two or more eligible items from $6.99 each"
    assert "buy 2 or more" in S._one(shaped(pp), {"title": pp, "brand_key": "papa johns", "min_qty": 2}, "America/New_York", True)
    tt = "Triple Treat Box: 2 medium pizzas from $21.99"
    assert "for a group" in S._one(shaped(tt), {"title": tt, "serves": "group", "min_qty": None}, "America/New_York", True)
    q = "$8 Quarter Pounder with Cheese meal with medium fries and a drink"
    s = S._one(shaped(q), {"title": q, "brand_key": "mcdonalds"}, "America/New_York", True)
    assert "may need the app" in s and "for a group" not in s, s
    one = "Personal Detroit-style parmesan crust pizza $5.99 each"
    s = S._one(shaped(one), {"title": one, "brand_key": "dominos", "serves": "one"}, "America/New_York", True)
    assert "group" not in s and "or more" not in s and "app" not in s, s


def test_roll_2026_11_17_an_ask_is_answered_in_its_own_words():
    """Review of #19: "waffles" was item pancake (ontology), and the empty answer said "no pancake deals". The word
    said is kept (intent item_words) and every answer that names the asked thing uses it. (Review of #24: waffle is
    now its own Dish, so the ask names it directly; a synonym still keeps its word: "flapjacks" are pancakes. Since
    2026-12-04 IPA is its own Dish under beer too.)"""
    p = I.parse("cheap Waffles", NOW)
    assert p["items"] == ["waffle"] and p["item_words"] == {}, p
    assert I.parse("pancakes", NOW)["item_words"] == {} and I.parse("taco", NOW)["item_words"] == {}
    assert I.parse("IPAs", NOW)["items"] == ["ipa"] and I.parse("ipas", NOW)["item_words"] == {"ipa": "IPA"}
    assert I.parse("flapjacks", NOW)["item_words"] == {"pancake": "flapjack"}
    assert R.ask_what(p) == "waffle" and S._ask_words(p) == "waffle" and S._find_what(p) == "waffle"
    for q in ("waffles", "pancakes"):
        say = S.search(*PHX, when=local(PHX, 9), intent=q)["say"].lower()
        assert ("pancake" in say) == (q == "pancakes"), (q, say)


def test_roll_2026_11_17_coverage_counts_the_pool_ranked():
    """The roll read 34 venues in the answer to no words (ranked in 1.6 km) and 183 in a food ask (ranked in 2.5 km):
    two pools, each counted right. Pinned: coverage.venues / local_deals count the circle location.radius_m names."""
    for q in (None, "tacos", "happy hour", "I'm hungry for lunch, show me the deals near me for lunch"):
        COV["calls"].clear()
        r = S.search(*PHX, when=local(PHX, 17), intent=q)
        rad = r["location"]["radius_m"]
        if r["location"].get("near_m"):              # find mode: coverage was read for the circle ranked
            assert len(COV["calls"]) == 1 and COV["calls"][0][2] <= rad, (q, COV["calls"], rad)
        vs, _ = S.read_graph(*PHX, rad)
        assert r["coverage"]["venues"] == len(vs), (q, rad, r["coverage"], len(vs))
        far = [d for d in r["deals"] + r.get("chains", []) if d["venue"]["distance_m"] > rad]
        assert not far, (q, rad, [d["venue"]["distance_m"] for d in far])


def test_unread_area_answers_from_the_store():
    """(2026-11-24) There is no ask-time discovery: no jobs module is consulted, ATLAS_DISCOVER and `discover` are
    ignored, and an area nobody has read says so while chain offers at branches there are still served."""
    assert "dealfinder.atlas.jobs" not in sys.modules or not hasattr(sys.modules["dealfinder.atlas.jobs"], "request")
    for env in ("0", "1", None):
        if env is None:
            os.environ.pop("ATLAS_DISCOVER", None)
        else:
            os.environ["ATLAS_DISCOVER"] = env
        for disc in (None, False, True, 0, 50):
            r = S.search(*WARM, discover=disc)
            assert r["coverage"]["status"] == "partial" and r["coverage"]["note"] == S.UNREAD_NOTE, r["coverage"]
            assert "_new_cells" not in r and r["say"].startswith(S.UNREAD_NOTE), r
    os.environ.pop("ATLAS_DISCOVER", None)
    # a chain branch in the unread area: its chain offer is served, and the lead says the local spots were not read
    v = venue(WARM, 250, 100, "Taco Bell", brand="tb", amenity="fast_food")
    did = deal(None, "$5 Cravings Box", dayparts=("lunch", "dinner"), cats=("food",), scope="brand", brand="tb",
               start=None, end=None, deal_type="bundle", basis=("bundle_price",))
    con.commit()
    try:
        r = S.search(*WARM, when="12:30pm")   # lunch, so the lunch/dinner offer is on whatever the wall clock says
        rows = r["deals"] + r.get("chains", [])
        assert any(d.get("chain") for d in rows), r
        assert r["coverage"]["status"] == "partial" and r["coverage"].get("only_chains"), r["coverage"]
        assert r["say"].startswith("Local spots here have not been checked; chain offers: "), r["say"]
        assert "search" not in r["say"].lower(), r["say"]
    finally:
        con.execute("DELETE FROM deals WHERE deal_id=?", (did,))
        con.execute("DELETE FROM chain_offer WHERE brand_key='tb'")
        con.execute("DELETE FROM venues WHERE venue_id=?", (v,))
        con.commit()


def test_validators():
    bad = [dict(lat=91, lon=0), dict(lat="abc", lon=0), dict(lat=None, lon=0), dict(lat=0, lon=181), dict(lat=float("nan"), lon=0),
           dict(lat=1, lon=1, limit=0), dict(lat=1, lon=1, limit=26), dict(lat=1, lon=1, limit=2.5),
           dict(lat=1, lon=1, radius_m=50), dict(lat=1, lon=1, radius_m=8001), dict(lat=1, lon=1, wait_s=91),
           dict(lat=1, lon=1, wait_s=-1), dict(lat=1, lon=1, when="yesterday-ish"), dict(lat=1, lon=1, when="2020-01-01T12:00:00"),
           dict(lat=1, lon=1, when="2030-06-01T12:00:00+00:00"), dict(lat=1, lon=1, when="<script>alert(1)</script>"),
           dict(lat=1, lon=1, exclude=["zzzz"]), dict(lat=1, lon=1, exclude="<script>"), dict(lat=1, lon=1, exclude=5),
           dict(lat=1, lon=1, client=""), dict(lat=1, lon=1, client="x" * 200), dict(lat=1, lon=1, intent="q" * 301),
           dict(lat=True, lon=1), dict(lat=1, lon=1, fields="everything")]
    for kw in bad:
        try:
            S.search(**kw)
        except S.BadRequest as e:
            assert str(e) and "Traceback" not in str(e)
        else:
            raise AssertionError(f"accepted: {kw}")
    now = datetime.now(ZoneInfo("America/Denver"))
    for delta in (timedelta(hours=-23), timedelta(days=13, hours=23), timedelta(0)):
        S.search(*DEN, when=(now + delta).isoformat())                 # inside [now - 1 day, now + 14 days]
    for delta in (timedelta(days=-1, hours=-1), timedelta(days=14, hours=1)):
        try:
            _search(*DEN, when=(now + delta).isoformat())
            raise AssertionError("out-of-range when accepted")
        except S.BadRequest as e:
            assert "out of range" in str(e)
    S.search(*DEN, when=(now - timedelta(days=30)).isoformat(), strict_when=False)      # legacy wrappers: a year
    assert S.search(*SD, radius_m=8000, limit=25, when=local(SD, 17))["location"]["radius_m"] == 8000


def test_response_size_budget():
    r = S.search(*SD, when=local(SD, 17))
    # (2026-12-15, random-city eval) 10, as /tools.json promises and the launch bar counts
    every = len(S.search(*SD, when=local(SD, 17), limit=25)["deals"])
    assert S.DEFAULT_LIMIT == 10 and len(r["deals"]) == min(10, every), ("the default is 10 deals", len(r["deals"]), every)
    r = S.search(*SD, when=local(SD, 17), limit=10)
    assert len(r["deals"]) >= 8
    size = len(json.dumps(r).encode())
    # 6000 before third-party rows said so in words; 6300 before coverage said what was read and when (2026-11-26:
    # the note and coverage.freshness, about 230 bytes, on every answer of an area that was read)
    # 6600 before typed refs (2026-12-04, ontology step 2: `ref` and `venue.ref` on every row, about 95 bytes a row,
    # so an agent can go from a row to its object with get_object)
    # 6900 before typed conditions (2026-12-06, atlas/conditions.py: `conditions` on a row whose words state one, the
    # typed part only in the lean answer, about 40 bytes a condition; this fixture's rows carry three)
    # 7100 before later-today rows filled the answer, and an ask that names a time was filled toward ten rows (2026-12-22)
    assert size < 7900, f"{size} bytes for {len(r['deals'])} deals"
    per = [len(json.dumps(d)) for d in r["deals"]]
    assert max(per) < 800, per                 # (700 before typed refs)
    full = len(json.dumps(S.search(*SD, when=local(SD, 17), limit=10, fields="full")).encode())
    assert full > size, "fields=full returns everything; the default is the lean form"
    blob = json.dumps(r)
    for padding in ("delivery_offers", "card_perks", "memberships", "perks"):
        assert padding not in blob
    small = S.search(*SD, when=local(SD, 17), limit=3)
    # 2600 before 2026-11-26; 2900 before coverage.venue_states (2026-11-30: the circle's venues counted by state,
    # about 80 bytes here, so an agent never reads "no deals" into a place whose site was not read)
    # (3000 before typed refs; 3300 before understood.query, the typed query the words were read into: step 3)
    assert len(json.dumps(small).encode()) < 3450, len(json.dumps(small).encode())
    globals()["SIZE_10"] = size


def test_request_log_is_rounded_and_wordless():
    S.flush_writes()
    n0 = con.execute("SELECT COUNT(*) FROM requests").fetchone()[0]
    S.search(SD[0] + 0.00123, SD[1], when=local(SD, 17), intent="tacos under $10 for my secret date with Sam")
    S.flush_writes()                                     # the log is written behind the answer, by one writer thread
    row = con.execute("SELECT * FROM requests ORDER BY id DESC LIMIT 1").fetchone()
    assert con.execute("SELECT COUNT(*) FROM requests").fetchone()[0] == n0 + 1
    assert row["lat2"] == round(SD[0] + 0.00123, 2) and row["lon2"] == round(SD[1], 2)
    assert row["intent"] == "taco,<=$10" and "secret" not in json.dumps(dict(row)) and "Sam" not in json.dumps(dict(row))
    assert row["coverage"] == "fresh" and row["n_deals"] == 2 and row["wall_ms"] >= 0


def test_hostile_text_is_cleaned_on_the_way_out():
    v2 = venue(DEN, 50, 50, "<b onmouseover=alert(3)>Evil Bar</b>", website="javascript:alert(4)")
    deal(v2, "</script><script>alert(1)</script> $2 beers‮", url="javascript:alert(5)", summary="<img src=x onerror=alert(2)>")
    con.commit()
    try:
        r = S.search(*DEN, when=local(DEN, 17), radius_m=500)
        blob = json.dumps(r)
        assert r["deals"] and "<script" not in blob and "<b " not in blob and "<img" not in blob and "\\u202e" not in blob
        assert "javascript:" not in blob and "website" not in r["deals"][0]["venue"] and r["deals"][0]["sources"] == []
    finally:
        con.execute("DELETE FROM deals WHERE venue_id=?", (v2,))
        con.execute("DELETE FROM venues WHERE venue_id=?", (v2,))
        con.commit()


def test_missing_modules_degrade():
    """With venues not importable the read still answers from the store (time zone from the longitude)."""
    saved = {k: sys.modules.pop(k) for k in ("dealfinder.atlas.venues",)}
    sys.modules["dealfinder.atlas.venues"] = None       # import raises ImportError
    try:
        r = S.search(*SD, radius_m=1500, discover=False)
        assert r["deals"] and r["coverage"]["status"] == "partial" and r["location"]["tz"].startswith("UTC-08")
    finally:
        sys.modules.update(saved)


# ------------------------------------------------------------------ fixes of 2026-11-09 (real-data review)

def test_local_time_is_the_time_the_answer_is_for():
    """`when` three days ahead: location.local_time is that time (not the server clock), asked_at is the clock, and
    every status is judged AT that time: a deal on then is "on_then" (never "on now", never "other_day")."""
    tz = ZoneInfo("America/Los_Angeles")
    clock = datetime.now(tz).replace(hour=15, minute=41, second=0, microsecond=0)
    ask = (clock + timedelta(days=3)).replace(hour=16, minute=30)
    r = _search(*SD, when=ask.isoformat(), _now=clock.isoformat())
    assert r["location"]["local_time"] == ask.isoformat(timespec="minutes"), r["location"]
    assert r["location"]["asked_at"] == clock.isoformat(timespec="minutes")
    d = r["deals"][0]
    day = R.DAY_NAMES[ask.weekday()]
    assert d["title"] == "$1 oysters and $5 drafts" and d["when"]["text"] == f"on then, {day} 4-7pm", d["when"]
    assert d["when"]["status"] == "on_then" and "on now" not in r["say"] and f"{day} 4-7pm" in r["say"], r["say"]
    assert r["worth_mentioning"] is True, "it is on at the moment that was asked about"
    assert not any(x["when"]["status"] == "on_now" for x in r["deals"])
    assert r["next"]["when"] == ask.isoformat(timespec="minutes")
    # no `when`: local_time is the clock and there is no asked_at
    r = _search(*SD, _now=clock.isoformat())
    assert r["location"]["local_time"] == clock.isoformat(timespec="minutes") and "asked_at" not in r["location"]
    assert "when" not in r["next"], "an ask about now stays about now on the next page"
    # a daypart word does not move the clock: "happy hour" asked at 9am is answered for 9am
    r = _search(*SD, intent="happy hour", _now=clock.replace(hour=9, minute=0).isoformat())
    assert r["location"]["local_time"][11:16] == "09:00" and "asked_at" not in r["location"]
    assert r["deals"][0]["when"]["text"] == "today 4-7pm"
    # ... a time in the words does
    r = _search(*SD, intent="drinks at 5pm", _now=clock.replace(hour=9, minute=0).isoformat())
    assert r["location"]["local_time"][11:16] == "17:00" and r["location"]["asked_at"][11:16] == "09:00"
    assert r["deals"][0]["when"]["status"] == "on_then"


def test_named_daypart_filters_and_also_is_separate():
    """Breakfast at 8am: `deals` holds only breakfast things; other strong deals on now go in `also`; nothing pads."""
    r = S.search(*SD, when=local(SD, 8), intent="breakfast")
    assert titles(r) == ["$3 latte and a pastry"], titles(r)
    # a meal ask is find mode (round 7): honest about the count, grouped
    assert r["say"].startswith("Only 1 breakfast deal known within 1.6 km; on now: $3 latte and a pastry at Morning Cup"), r["say"]
    assert r["mode"] == "find" and r["deals"][0]["group"] == "match_now" and r["groups"][0]["n"] == 1
    also = [d["title"] for d in r.get("also", [])]
    assert len(also) <= 3 and "$1 oysters and $5 drafts" not in also, ("happy hours are 8 hours away", also)
    for d in r.get("also", []):
        assert d["when"]["status"] in ("on_now", "starts_soon"), d
    ids = [d["id"][:8] for d in r["deals"] + r.get("also", [])]
    assert "next" not in r, "one breakfast deal, shown: nothing more to page to"
    # lunch at noon: lunch-tagged deals; the breakfast and happy-hour ones are not mixed in
    r = S.search(*SD, when=local(SD, 12), intent="lunch")
    assert set(titles(r)) <= {"$2 street tacos all day Tuesday-style, every day", "$9 two slices and a soda lunch special",
                              "$8 burger and fries", "$6.99 any footlong with code"}, titles(r)
    assert len(titles(r)) >= 3
    # no intent at 8am: only what fits a morning; the list is NOT padded with lunch specials or tonight's happy hours
    # (round 4: 0 of 8 NYC points had a usable breakfast #1; wine, oysters and burgers led), and `say` says it is thin
    r = S.search(*SD, when=local(SD, 8))
    assert titles(r) == ["$3 latte and a pastry"] and "also" not in r, titles(r)
    assert r["say"].startswith("Few breakfast deals near here: $3 latte and a pastry at Morning Cup"), r["say"]


def test_right_now_ask_is_not_crowded_by_later_or_other_days():
    v2 = venue(SD, 120, 120, "Thursday Tap")
    did = deal(v2, "$5 taps and $5 wings on Thursdays from 6pm to close", start="18:00", end="22:00",
               days=[(datetime.now(ZoneInfo("America/Los_Angeles")).weekday() + 2) % 7], cats=("drinks", "food"))
    con.commit()
    try:
        r = S.search(*SD, when=local(SD, 9), limit=25)
        assert did not in [d["id"] for d in r["deals"]], "a deal two days away is not an answer to 'now'"
        assert all(d["when"]["status"] != "other_day" for d in r["deals"])
        st = [d["when"]["status"] for d in r["deals"]]
        assert st == sorted(st, key=["on_now", "starts_soon", "later_today"].index), st
        # ... unless nothing else exists there, and then it is labelled
        r = S.search(SD[0] + 120 / 111_000, SD[1] + 120 / (111_000 * 0.84), when=local(SD, 9), radius_m=100)
        assert not r["deals"], "another day's row never leads (review of #31): it is a labelled alternative"
        alt = r["alternatives"][0]
        assert alt["id"] == did and alt["alt"] == "next_on" and alt["when"]["status"] == "other_day", alt
        assert alt["title"] == "$5 taps and $5 wings" and alt["when"]["schedule"].endswith("6-10pm")
        assert "Coming up: " in r["say"], r["say"]
    finally:
        con.execute("DELETE FROM deals WHERE deal_id=?", (did,))
        con.execute("DELETE FROM venues WHERE venue_id=?", (v2,))
        con.commit()


def test_summaries_an_agent_relays_are_one_clean_sentence():
    """(2026-11-20, live) McDonald's $4 breakfast meal summary read "...a limited-time meal deal ordered. prices and
    participation may vary. excludes delivery.; At participating locations" and Dairy Queen's sentence said "$8 $8 meal
    deal". A summary is one sentence; a priced name is said once; a chain's limited-time offer says so in `when`."""
    one = S.one_sentence
    assert one("Pick a sausage McMuffin meal for $4; this is a limited-time meal deal ordered. prices and participation "
               "may vary. excludes delivery.; At participating locations") == \
        ("Pick a sausage McMuffin meal for $4; this is a limited-time meal deal; prices and participation may vary; "
         "excludes delivery; at participating locations.")
    assert one("Valid at St. Louis stores. Ends Dec 1.") == "Valid at St. Louis stores; ends Dec 1."
    assert one("McDonald's app also has it. DQ Rewards needed.") == "McDonald's app also has it; DQ Rewards needed."
    assert one("A $8 $8 meal deal") == "A $8 meal deal."
    # (review of #42) stored summaries cut off mid-clause, repeated clauses, the reader's notes on its excerpt
    assert one("Get 4-piece nuggets and small fries for from $5, a limited-time meal deal; prices and participation may "
               "vary and delivery is excluded. prices and participation may") == \
        "Get 4-piece nuggets and small fries from $5, a limited-time meal deal; prices and participation may vary and delivery is excluded."
    assert one("Value menu covering breakfast items (McMuffin, hash browns) and lunch items (McDouble, small fries, "
               "medium. under") == "Value menu covering breakfast items (McMuffin, hash browns) and lunch items."
    assert one("$1 off a small pizza with code 3001; coupon acceptance varies by location; coupon acceptance varies by "
               "location") == "$1 off a small pizza with code 3001; coupon acceptance varies by location."
    assert one("Free dumplings for rewards members; the excerpt gives no end date or day/time limits.") == \
        "Free dumplings for rewards members."
    assert one("Two plates for $29; prices may vary by location; prices may vary by location and will be higher in "
               "some states, including but not limited to") == \
        "Two plates for $29; prices may vary by location and will be higher in some states."
    from dealfinder.atlas import discover
    assert discover._no_app_words("this is a limited-time meal deal ordered in the app.", "summary") == \
        "This is a limited-time meal deal."
    d = {"title": "$8 Meal Deal: cheeseburger or chicken strips, fries, drink and sundae, through Nov 29 at participating DQs",
         "venue": {"name": "Dairy Queen"}}
    raw = {"items": [{"name": "$8 meal deal", "price": 8.0}]}
    assert S._offer(d, raw, cap=30) == "$8 meal deal", S._offer(d, raw, cap=30)
    raw = {"items": [{"name": "cheeseburger meal", "price": 8.0}]}
    assert S._offer(d, raw, cap=30) == "$8 cheeseburger meal", S._offer(d, raw, cap=30)


def test_two_offers_from_one_sentence_are_one_row():
    """(2026-11-21, panel p1-086) one page sentence stored as two rows at one venue, same days and hours: one row says
    both; the same offer stored twice, one offer at two windows, or two readings of one happy hour are left alone."""
    url, q = "https://shorerider.example/", "pint night every thursday 5-8pm $6 pints of beer, 25% off appetizers"
    ev = [{"url": url, "quote": q, "kind": "venue_site", "page_confirmed": 1}]
    base = {"scope": "venue", "venue_id": "node/9", "days": "[3]", "start_time": "17:00", "end_time": "20:00",
            "serve_tier": "confirmed", "evidence": ev, "deal_type": "special"}
    a = {**base, "deal_id": "a", "title": "25% off appetizers during Thursday pint night, 5-8pm"}
    b = {**base, "deal_id": "b", "title": "$6 pints of beer during Thursday pint night, 5-8pm"}
    dup = {**base, "deal_id": "c", "title": "$6 pints on Thursday pint night"}            # shares "$6": not merged
    other_window = {**base, "deal_id": "d", "title": "$5 shots late night", "start_time": "22:00", "end_time": None}
    S.same_sentence([a, b, dup, other_window])
    assert [s["deal_id"] for s in a["_sibs"]] == ["b"], a.get("_sibs")
    assert "_sibs" not in other_window and [s["deal_id"] for s in dup.get("_sibs", [])] == ["a"]
    assert json.dumps(a) and a["_sibs"][0]["deal"] == {k: v for k, v in b.items() if k != "_sibs"}     # no circle
    t = S.join_offers(S.tidy_title(a["title"]), [S.tidy_title(b["title"])])
    assert t == "25% off appetizers and $6 pints of beer during Thursday pint night", t
    assert S.join_offers("$2 off tots", ["$5 off pitchers of beer"]) == "$2 off tots; also $5 off pitchers of beer"
    # the folded row is not said again further down the answer
    assert S.drop_folded([[a], [b, other_window]]) == [[a], [other_window]]
    # two happy-hour rows from one line are two readings of one happy hour
    h1 = {**base, "deal_id": "h1", "deal_type": "happy_hour", "title": "Happy hour: half-price beer, $6 margaritas"}
    h2 = {**base, "deal_id": "h2", "deal_type": "happy_hour", "title": "Happy hour: $5 house margaritas"}
    S.same_sentence([h1, h2])
    assert "_sibs" not in h1 and "_sibs" not in h2
    # a stated sibling is never said under a confirmed row's attribution
    s1 = {**base, "deal_id": "s1", "title": b["title"], "serve_tier": "stated"}
    a2 = {**base, "deal_id": "a2", "title": a["title"]}
    S.same_sentence([a2, s1])
    assert "_sibs" not in a2


def test_served_text_is_tidy():
    """Titles: no research asides, no window repeated from `when`. Summaries: no sourcing asides, no ellipsis."""
    tt = S.tidy_title
    assert tt("Mon-Thu 4-8pm: $6 draft beer and whiskey, $8 mules") == "$6 draft beer and whiskey, $8 mules"
    assert tt("Weekday happy hour 5-7 PM: $5 wells and drafts") == "$5 wells and drafts"
    assert tt("$4 Bud/Bud Light, $5 wells, $6 wine daily 3–7pm") == "$4 Bud/Bud Light, $5 wells, $6 wine"
    assert tt("Half off the entire bar, Mon–Fri until 7pm") == "Half off the entire bar"
    assert tt("Buy 1 get 1 beer, prosecco and well drinks, Mon–Sat 4–8pm (Sun 3–8pm)") == "Buy 1 get 1 beer, prosecco and well drinks"
    assert tt("Oyster Hour 4-5pm daily (oyster prices not posted on site)") == "Oyster Hour"
    assert tt("Happy hour 5–7pm Mon–Fri (no prices on the page)") == "Happy hour"
    assert tt("After Dark Fri & Sat 8 PM-close: $10 cocktails, $7 beers") == "After Dark: $10 cocktails, $7 beers"
    assert tt("Whiskey Wednesday 7–11pm: 10% off $10+ pours") == "Whiskey Wednesday: 10% off $10+ pours"
    # names and phrases that only look like a schedule are left alone
    for keep in ("Taco Tuesday: 10% off all food, $2.50 Mexican beer", "Sunday Funday: $3 mimosas",
                 "Free Mod Mondays: one free customization once a month on a Starbucks-chosen Monday",
                 "$1.25 wings all night Monday, 5-10 PM, plus rotating flavor of the night", "$5 beer and a shot",
                 "Weekday lunch: $20 burger with skinny fries, add a beer for $5", "$3 tacos (chicken or pork)"):
        assert tt(keep) == keep, (keep, tt(keep))
    assert tt("Mon-Thu 4-8pm: $6 drafts", has_schedule=False) == "Mon-Thu 4-8pm: $6 drafts", "kept when `when` cannot say it"
    # (2026-11-21) "night" / "day" after a noun is the offer's name, not schedule text (panel p1-086: "Thursday pint")
    assert tt("25% off appetizers during Thursday pint night, 5-8pm") == "25% off appetizers during Thursday pint night"
    assert tt("Monday wing night 5-11pm: buffalo or korean bbq wings") == "Monday wing night: buffalo or korean bbq wings"
    assert tt("Trivia night 7-9pm: $5 pitchers") == "Trivia night: $5 pitchers"
    assert tt("Bento box of the day, Mon-Fri until 5pm") == "Bento box of the day"
    assert tt("$6 house spirit mixers and $6 shots every Wednesday night") == "$6 house spirit mixers and $6 shots"
    assert tt("$2 off wells and drafts, all day Sunday") == "$2 off wells and drafts"
    ts = S.tidy_summary
    got = ts("Oyster Hour 4-5pm, per the venue's own home page; the page gives no oyster prices, and the hours header "
             "says Monday-Saturday while the sticker says daily, so confirm Sunday before going.", "Oyster Hour", [])
    assert got and "per the venue" not in got and "…" not in got and len(got) <= 140 and not got.endswith((",", " and")), got
    assert ts("Weekday happy hour until 7pm: half off the entire bar.", "Half off the entire bar, Mon–Fri until 7pm", []) is None
    assert S._cut("one two three four five six seven", 18) == "one two three four" and S._cut("alpha, beta and gamma", 14) == "alpha, beta"
    v2 = venue(DEN, 60, 60, "Aside Bar")
    deal(v2, "Oyster Hour 4-5pm daily (oyster prices not posted on site)", start="16:00", end="17:00",
         summary="Oyster Hour 4-5pm, per the venue's own home page; the page gives no oyster prices, so confirm before going.",
         items=[{"name": "oysters during oyster hour (prices not listed)", "price": None}])
    v3 = venue(DEN, -60, 60, "Seven Grander")
    deal(v3, "Mon-Thu 4-8pm: $6 draft beer and whiskey, $8 mules, Manhattans and old fashioneds", start="16:00", end="20:00",
         days=[0, 1, 2, 3, 4, 5, 6], summary="Happy hour $6 drafts per the venue's site.")
    con.commit()
    try:
        r = S.search(*DEN, when=local(DEN, 16, 10), radius_m=500)
        by = {d["venue"]["name"]: d for d in r["deals"]}
        a, g = by["Aside Bar"], by["Seven Grander"]
        assert a["title"] == "Oyster Hour" and "not posted" not in json.dumps(r) and "not listed" not in json.dumps(a), a
        assert "per the venue" not in json.dumps(r) and "prices not" not in json.dumps(r)
        assert "…" not in json.dumps(r, ensure_ascii=False)
        assert g["title"] == "$6 draft beer and whiskey, $8 mules, Manhattans and old fashioneds" and "summary" not in g
        assert g["when"]["text"] == "on now until 8pm" and g["when"]["schedule"] == "daily 4-8pm"
        assert r["say"].count("4-8pm") == 0 and r["say"].count("until 8pm") == 1, ("the window is said once", r["say"])
        full = S.search(*DEN, when=local(DEN, 16, 10), radius_m=500, fields="full")
        gf = next(d for d in full["deals"] if d["venue"]["name"] == "Seven Grander")
        assert gf["title_raw"].startswith("Mon-Thu 4-8pm: ") and gf["summary"], "fields=full keeps what is stored"
    finally:
        for vid in (v2, v3):
            con.execute("DELETE FROM deals WHERE venue_id=?", (vid,))
            con.execute("DELETE FROM venues WHERE venue_id=?", (vid,))
        con.commit()


def test_say_never_cuts_a_word():
    v2 = venue(DEN, 70, 0, "Wordy Whiskey Bar")
    deal(v2, "$6 draft beer and whiskey, $8 mules, Manhattans, negronis, sazeracs, spritzes and old fashioneds all "
             "evening", start="16:00", end="20:00",
         items=[{"name": "draft beer", "price": 6}, {"name": "mules, Manhattans and old fashioneds", "price": 8}])
    v3 = venue(DEN, -70, 0, "Second Bar")
    deal(v3, "$5 wells")
    con.commit()
    try:
        r = S.search(*DEN, when=local(DEN, 17), radius_m=500)
        say = r["say"]
        assert "…" not in say and "old fashione " not in say and len(say) <= S.SAY_MAX, say
        assert say == ("$5 wells at Second Bar (on now until 7pm, 1 min walk). Next: $6 draft beer and whiskey, $8 mules, "
                       "Manhattans at Wordy Whiskey Bar (on now until 8pm, 1 min walk)."), say
        wordy = next(d for d in r["deals"] if d["venue"]["name"] == "Wordy Whiskey Bar")
        assert wordy["title"].endswith("old fashioneds all evening"), "the JSON title is whole; only `say` is shortened"
        for n in range(12):                       # however many deals there are, never more than SAY_MAX
            assert len(S.search(*SD, when=local(SD, 17), limit=n + 1)["say"]) <= S.SAY_MAX
    finally:
        for vid in (v2, v3):
            con.execute("DELETE FROM deals WHERE venue_id=?", (vid,))
            con.execute("DELETE FROM venues WHERE venue_id=?", (vid,))
        con.commit()


def test_value_menus_trail_and_sweepstakes_are_never_served():
    v2 = venue(DEN, 80, 80, "Taco Bell", brand="tacobell")
    menu = deal(None, "Luxe Value Menu items at $3 or less, incl. Chicken Crunchadillas", scope="brand", brand="tacobell",
                start=None, end=None, dayparts=(), cats=("food",), deal_type="price_point",
                items=[{"name": "cheesy roll up", "price": 1.19}])
    v3 = venue(DEN, -80, 80, "Starbucks", brand="starbucks")
    game = deal(None, "Uncap, Scan & Win: daily instant-win game for Bonus Stars, free grande drink or bakery item",
                scope="brand", brand="starbucks", start=None, end=None, dayparts=(), cats=("coffee",), deal_type="special",
                items=[{"name": "free grande drink (prize)", "price": 0}])
    v4 = venue(DEN, 0, 300, "Modest Pub")
    deal(v4, "$1 off drafts")
    con.commit()
    try:
        r = S.search(*DEN, when=local(DEN, 17), radius_m=600)
        ids = [d["id"] for d in r["deals"]]
        assert game not in ids and "Scan & Win" not in json.dumps(r), "sweepstakes are never served"
        assert ids[-1] == menu and len(ids) == 2, "the value menu is shown last, behind even a weak real deal"
        assert r["deals"][-1]["standing_menu"] is True and r["deals"][-1]["why"]["value"] <= R.STANDING_CAP
        assert r["say"].startswith("$1 off drafts at Modest Pub"), r["say"]
        r = S.search(*DEN, when=local(DEN, 17), radius_m=600, intent="breakfast")
        assert r["deals"] == [] and "also" not in r, "neither is offered as an 'also'"
    finally:
        con.execute("DELETE FROM deals WHERE deal_id IN (?,?)", (menu, game))
        for vid in (v2, v3, v4):
            con.execute("DELETE FROM deals WHERE venue_id=?", (vid,))
            con.execute("DELETE FROM venues WHERE venue_id=?", (vid,))
        con.commit()


# ------------------------------------------------------------------ intent

NOW = datetime(2026, 11, 10, 14, 10, tzinfo=ZoneInfo("America/New_York"))     # Tuesday 2:10pm


def P(q, now=NOW):
    return I.parse(q, now)


def W(r):
    return r["when"].strftime("%a %H:%M") if r["when"] else None


def test_intent_phrasings():
    cases = [
        # (text, expected subset)
        ("what's good and cheap near me right now", dict(cheap=True, near_me=True, place=None, when=None, about_now=True, items=[])),
        ("$1 oysters happy hour", dict(dayparts=["happy_hour"], items=["oyster"], max_price=1.0, when=None)),
        ("breakfast deal near Times Square", dict(dayparts=["breakfast"], place="Times Square", when=None, near_me=False)),
        ("where can I get a $5 beer in Bushwick", dict(items=["beer"], max_price=5.0, place="Bushwick", when=None)),
        ("Thursday 5:30pm drinks", dict(categories=["drinks"], when="Thu 17:30", about_now=False)),
        ("tacos under $10", dict(items=["taco"], max_price=10.0, when=None)),
        ("happy hour", dict(dayparts=["happy_hour"], daypart_source="text", when=None, when_source="now")),
        ("happy hour near me", dict(dayparts=["happy_hour"], near_me=True, place=None)),
        ("lunch", dict(dayparts=["lunch"], when=None, about_now=True)),
        ("cheap breakfast", dict(dayparts=["breakfast"], cheap=True, when=None)),
        ("late night food", dict(dayparts=["late_night"], categories=["food"], when=None)),
        ("dinner tonight", dict(dayparts=["dinner"], when="Tue 19:00")),
        ("drinks after work", dict(dayparts=["happy_hour"], categories=["drinks"], when=None)),
        ("tomorrow morning coffee", dict(items=["coffee"], when="Wed 08:30", about_now=False)),
        ("brunch this weekend", dict(dayparts=["brunch"], when="Sat 11:30")),
        ("pizza near me", dict(items=["pizza"], near_me=True, place=None)),
        ("sushi in the East Village tonight", dict(items=["sushi"], place="the East Village", when="Tue 19:00")),
        ("anything open now", dict(when=None, about_now=True, items=[], categories=[])),
        ("", dict(dayparts=["lunch"], daypart_source="clock", when=None, place=None)),
        ("best margaritas around here", dict(items=["margarita"], near_me=True, cheap=False)),
        ("wings and beer at 7", dict(items=["wing", "beer"], when="Tue 19:00", categories=[])),
        ("burger deals in 30 minutes", dict(items=["burger"], when="Tue 14:40", place=None)),
        ("coffee and a bagel before work", dict(dayparts=["breakfast"], items=["bagel", "coffee"])),
        ("date night dinner Friday", dict(dayparts=["dinner"], when="Fri 19:00")),
        ("half price wine", dict(items=["wine"], max_price=None)),
        ("something sweet", dict(categories=["dessert"])),
        ("ramen near Union Square, San Francisco", dict(items=["ramen"], place="Union Square, San Francisco")),
        ("happy hour friday near the Gaslamp", dict(dayparts=["happy_hour"], when="Fri 17:00", place="the Gaslamp")),
        ("deals for lunch under 15 bucks", dict(dayparts=["lunch"], max_price=15.0)),
        ("where should I eat", dict(categories=["food"], when=None)),
        ("mexican food tonight at 8pm", dict(cuisines=["mexican"], when="Tue 20:00")),
        ("late night tacos", dict(dayparts=["late_night"], items=["taco"], when=None)),
        ("food at 17:30", dict(when="Tue 17:30", dayparts=["happy_hour"], daypart_source="clock")),
        ("oysters in an hour", dict(items=["oyster"], when="Tue 15:10")),
        ("thai or indian for dinner, under $20", dict(cuisines=["thai", "indian"], dayparts=["dinner"], max_price=20.0)),
        ("is there a bar with cheap drinks near Wrigley Field right now", dict(categories=["drinks"], cheap=True,
                                                                              place="Wrigley Field", when=None)),
        ("<script>alert(1)</script>", dict(items=[], place=None, when=None)),
        ("deals within walking distance", dict(near_me=True, place=None)),
        ("breakfast sandwich and coffee tomorrow at 7am", dict(items=["breakfast sandwich", "coffee"], when="Wed 07:00")),
    ]
    assert len(cases) >= 30
    for q, want in cases:
        r = P(q)
        for k, v in want.items():
            got = W(r) if k == "when" else r[k]
            assert got == v, f"{q!r}: {k} = {got!r}, expected {v!r}"
        assert set(r["dayparts"]) <= set(store.DAYPARTS) and r["dayparts"], q
        assert set(r["categories"]) <= set(store.CATEGORIES), q


def test_intent_clock_defaults_and_shifts():
    tz = ZoneInfo("America/New_York")
    for h, dp in ((6, "breakfast"), (9, "breakfast"), (12, "lunch"), (16, "happy_hour"), (19, "dinner"), (23, "late_night"),
                  (2, "late_night")):
        assert P("", datetime(2026, 11, 10, h, 0, tzinfo=tz))["dayparts"] == [dp], h
    assert P("", datetime(2026, 11, 14, 11, 0, tzinfo=tz))["dayparts"] == ["brunch"]            # Saturday late morning
    # a daypart that is on right now does not move the ask
    assert P("happy hour", datetime(2026, 11, 10, 16, 30, tzinfo=tz))["when"] is None
    assert P("late night food", datetime(2026, 11, 11, 0, 30, tzinfo=tz))["when"] is None       # 12:30am: still late night
    # one that is over for today does not move the clock either: the deals carry "tomorrow 4-7pm" themselves
    assert P("happy hour", datetime(2026, 11, 10, 21, 0, tzinfo=tz))["when"] is None
    assert P("cheap breakfast", datetime(2026, 11, 10, 17, 35, tzinfo=tz))["when_source"] == "now"
    assert W(P("breakfast", datetime(2026, 11, 10, 7, 0, tzinfo=tz))) is None
    # "right now" wins over a daypart word
    r = P("happy hour right now", datetime(2026, 11, 10, 8, 0, tzinfo=tz))
    assert r["when"] is None and r["about_now"] and r["dayparts"] == ["happy_hour"]
    # "tonight" said late in the evening means now; a weekday name said on that weekday with no time means today
    assert P("drinks tonight", datetime(2026, 11, 10, 21, 30, tzinfo=tz))["when"] is None
    assert P("tuesday deals", NOW)["when"] is None
    assert W(P("next tuesday lunch", NOW)) == "Tue 12:30" and P("next tuesday lunch", NOW)["when"].day == 17
    # never raises
    for junk in (None, "   ", "💸🍕" * 50, "a" * 5000, "at at at 99pm in in near near", "$$$ under under $", "in 999 hours"):
        assert isinstance(I.parse(junk, NOW), dict)
    assert I.summary(P("tacos under $10 for Sam")) == "taco,<=$10"
    assert I.summary(P("happy hour drinks")) == "happy_hour,drinks"


# ------------------------------------------------------------------ round 3 (2026-11-09): the three black-box batteries

def test_fuzz_every_venue_and_deal_in_the_real_graph_never_raises():
    """Opening hours past midnight ("Mo-Su 11:00-26:00", 274 venues) crashed every request near such a venue. This
    runs the ranking over EVERY venue and deal of a graph at several times of day, for several asks, and asserts
    nothing raises and no row had to be skipped. The graph is this suite's own test DB (plus a venue open past
    midnight) unless ATLAS_FUZZ_DB names a real one (read-only): the live data/atlas.db changes under the test, so it
    is never read by default (review of #23)."""
    import sqlite3
    real = os.environ.get("ATLAS_FUZZ_DB")
    if not real:
        late = venue((44.0, -100.0), 0, 0, "Fuzz Late Bar", oh="Mo-Su 11:00-26:00")
        deal(late, "$3 wells till close", start="22:00", end="02:00")
        deal(late, "Taco plate $5", dayparts=("lunch",), cats=("food",), tag_items=("taco",), start=None, end=None)
        con.commit()
    path = real or os.environ["DEALFINDER_ATLAS_DB"]
    if not os.path.exists(path):
        print("  (skipped: no graph at", path + ")")
        return
    db = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    venues = {r["venue_id"]: dict(r) for r in db.execute("SELECT * FROM venues")}
    specs = {v["opening_hours"] for v in venues.values() if v["opening_hours"]}
    past_midnight = 0
    for spec in specs:                                   # every opening_hours string on the map, every weekday
        for dow in range(7):
            got = R.opening_spans(spec, dow)
            assert got is None or all(0 <= a <= 1440 and 0 <= b <= 1440 for a, b in got), (spec, got)
        if __import__("re").search(r"-\s*2[5-9]:\d\d", spec):
            past_midnight += 1
            assert any(R.opening_spans(spec, d) for d in range(7)), f"{spec!r} must parse (26:00 = 2am next day)"
    deals = [dict(r) for r in db.execute("SELECT * FROM deals WHERE status='active'")]
    tags: dict = {}
    for r in db.execute("SELECT deal_id, dim, value FROM tags"):
        tags.setdefault(r["deal_id"], {}).setdefault(r["dim"], []).append(r["value"])
    by_brand: dict = {}
    for v in venues.values():
        if v["brand_key"]:
            by_brand.setdefault(v["brand_key"], []).append(v)
    cells: dict = {}
    for d in deals:
        d["tags"] = tags.get(d["deal_id"], {})
        where = [venues[d["venue_id"]]] if d["scope"] == "venue" and d["venue_id"] in venues else by_brand.get(d["brand_key"], [])[:40]
        for i, v in enumerate(where):
            cells.setdefault(v["cell"], []).append({**d, "venue": {**v, "distance_m": 100 + 37 * (i % 40)}})
    assert (len(deals) > 500 and len(cells) > 50) if real else (deals and cells), "the graph has rows"
    tz = ZoneInfo("America/New_York")
    times = [datetime(2026, 11, 10, 1, 33, tzinfo=tz), datetime(2026, 11, 10, 8, 0, tzinfo=tz),
             datetime(2026, 11, 10, 12, 30, tzinfo=tz), datetime(2026, 11, 13, 17, 30, tzinfo=tz),
             datetime(2026, 11, 14, 20, 24, tzinfo=tz), datetime(2026, 11, 14, 23, 30, tzinfo=tz),
             datetime(2026, 11, 15, 3, 5, tzinfo=tz)]
    asks = [None, "happy hour", "tacos under $5", "breakfast", "late night food", "cheap drinks", "brunch", "coffee"]
    ranked = 0
    for now in times:
        intents = [I.parse(a, now) if a else None for a in asks]
        for cell, rows in cells.items():
            for intent in intents:
                r = R.rank_all(rows, {"now": now, "intent": intent})
                assert r["skipped"] == 0, (cell, now, intent and I.summary(intent))
                ranked += len(r["deals"])
            r = R.rank_all(rows, {"now": now + timedelta(days=2), "ref_now": now, "exclude": [rows[0]["deal_id"][:8]]})
            assert r["skipped"] == 0
        for v in list(venues.values())[::7]:             # a deal with no hours at every seventh venue: opening-hours paths
            R.time_status({"title": "x", "deal_type": "happy_hour"}, v, now)
            R.time_status({"title": "x", "start_time": "21:00"}, v, now)
    assert ranked > (1000 if real else 0)
    print(f"  (fuzz: {len(venues)} venues, {len(specs)} opening_hours strings, {past_midnight} past midnight, "
          f"{len(deals)} deals, {len(times)} times x {len(asks)} asks)")


def test_the_ask_is_a_venues_name():
    """"City Tacos", "Coin-Op": q names a venue nearby -> that venue's deals first, whatever the words usually mean."""
    v1 = venue(SD, 60, 60, "City Tacos", cuisine="mexican")
    d1 = deal(v1, "Taco Tuesday: 10% off all food, $2.50 Mexican beer", start=None, end=None, days=[1], deal_type="special")
    d1b = deal(v1, "$4 margaritas", days=[4], start="20:00", end="23:00")
    v2 = venue(SD, -80, 40, "Coin-Op Game Room")
    d2 = deal(v2, "$5 wells and drafts")
    v3 = venue(SD, 90, -90, "Late Night Ramen at Takashi")
    v4 = venue(SD, 120, 30, "Empty Glass Tavern")
    con.commit()
    try:
        r = S.search(*SD, when=local(SD, 17), intent="City Tacos")
        assert r["match"]["venue"] == "City Tacos" and r["match"]["deals"] == 2, r.get("match")
        assert [d["venue"]["name"] for d in r["deals"][:2]] == ["City Tacos", "City Tacos"] and r["deals"][0]["rank_tier"] == 0
        assert "City Tacos" in r["say"] and len(r["deals"]) > 2, "the usual list follows the venue's own deals"
        assert titles(r)[2] == "$1 oysters and $5 drafts", "'tacos' in a venue's name is not an item filter"
        r = S.search(*SD, when=local(SD, 17), intent="Coin-Op")
        assert r["match"] == {"venue": "Coin-Op Game Room", "deals": 1} and r["deals"][0]["title"] == "$5 wells and drafts"
        r = S.search(*SD, when=local(SD, 17), intent="coin op happy hour")
        assert r["match"]["venue"] == "Coin-Op Game Room" and r["deals"][0]["venue"]["name"] == "Coin-Op Game Room"
        r = S.search(*SD, when=local(SD, 17), intent="Subway")
        assert r["match"]["venue"] == "Subway" and r["deals"][0]["brand"] == "Subway" and r["deals"][0]["rank_tier"] == 0
        r = S.search(*SD, when=local(SD, 17), intent="Empty Glass Tavern")
        assert r["match"] == {"venue": "Empty Glass Tavern", "deals": 0} and r["say"].startswith("No deals known for Empty Glass Tavern.")
        # ask words alone never match a venue: "late night food" is not "Late Night Ramen at Takashi", "tacos" not "City Tacos"
        for q in ("late night food", "tacos", "cheap tacos near me", "happy hour"):
            assert "match" not in S.search(*SD, when=local(SD, 17), intent=q), q
    finally:
        for d in (d1, d1b, d2):
            con.execute("DELETE FROM deals WHERE deal_id=?", (d,))
        for v in (v1, v2, v3, v4):
            con.execute("DELETE FROM venues WHERE venue_id=?", (v,))
        con.commit()


def test_a_place_inside_q_is_looked_for_near_the_caller():
    """With the caller's lat/lon, words are a place only after an explicit "in / near / around X": "lunch in FiDi".
    The place is resolved NEAR the caller (the map's own neighbourhood names first), never to another continent, and
    never silently; a bare name ("Joe's Shanghai", "happy hour Zzyzx Flats") never moves the search or raises."""
    geo_calls = []
    venues_stub.places_near = lambda lat, lon, reach_m=2500: [
        {"name": "Phoenix Heights", "lat": PHX[0], "lon": PHX[1], "kind": "suburb", "distance_m": 9000}]
    venues_stub.geocode_place = lambda text, near=None: geo_calls.append((text, near)) or None
    try:
        r = S.search(PHX[0] + 0.08, PHX[1], when=local(PHX, 17), intent="happy hour deals in Phoenix Heights")
        assert r["location"]["place_in_q"] == "Phoenix Heights" and r["location"]["label"] == "Phoenix Heights"
        assert abs(r["location"]["lat"] - PHX[0]) < 1e-4 and r["location"]["moved_from"]["lat"] == round(PHX[0] + 0.08, 5)
        assert titles(r)[0] == "$5 margaritas"
        # found on the map; the geocoder is asked once, near that point, only to refine the centroid to where the
        # venues are (round 4: "in Pacific Beach" landed 1.4 km inland of where place= put it). It found nothing here
        assert geo_calls == [("Phoenix Heights", (PHX[0], PHX[1]))], geo_calls
        geo_calls.clear()
        venues_stub.geocode_place = lambda text, near=None: {"lat": PHX[0] + 0.004, "lon": PHX[1], "label": "Phoenix Heights, AZ"}
        r2 = S.search(PHX[0] + 0.08, PHX[1], when=local(PHX, 17), intent="happy hour deals in Phoenix Heights")
        assert abs(r2["location"]["lat"] - (PHX[0] + 0.004)) < 1e-4 and r2["location"]["label"] == "Phoenix Heights", r2["location"]
        venues_stub.geocode_place = lambda text, near=None: {"lat": PHX[0] + 0.3, "lon": PHX[1], "label": "Phoenix Heights, NM"}
        r2 = S.search(PHX[0] + 0.08, PHX[1], when=local(PHX, 17), intent="happy hour deals in Phoenix Heights")
        assert abs(r2["location"]["lat"] - PHX[0]) < 1e-4, "a geocoder answer 30 km off is another place: the centroid stands"
        venues_stub.geocode_place = lambda text, near=None: geo_calls.append((text, near)) or None
        # never silently: the hint and the say both name the place the answer is for
        assert r["hint"].startswith("Searched near Phoenix Heights because the ask said so") and \
            "This is for Phoenix Heights, the place named in your words." in r["say"], (r["hint"], r["say"])
        # the same words without "in": a name, not a place. Nothing moves, nothing is geocoded
        r = S.search(PHX[0] + 0.08, PHX[1], when=local(PHX, 17), intent="happy hour deals Phoenix Heights")
        assert "moved_from" not in r["location"] and abs(r["location"]["lat"] - (PHX[0] + 0.08)) < 1e-4 and not geo_calls
        assert r["hint"].startswith("'Phoenix Heights' was not recognised as a venue near here"), r.get("hint")
        # a venue name that is somewhere else ("Joe's Shanghai" from Flushing moved the search 12 km): ignored
        venues_stub.geocode_place = lambda text, near=None: geo_calls.append((text, near)) or (PHX[0], PHX[1], "Joe's Shanghai, Phoenix")
        for q in ("Joe's Shanghai", "The Stag's Head", "happy hour at Joe's Shanghai", "Zzyzx Flats tacos"):
            r = S.search(*SD, when=local(SD, 17), intent=q)
            assert "moved_from" not in r["location"] and abs(r["location"]["lat"] - SD[0]) < 1e-4, (q, r["location"])
            if q in ("Joe's Shanghai", "The Stag's Head"):     # nothing but a name: said plainly, first
                assert r["match"] == {"venue": None, "unknown": q, "deals": 0}, (q, r.get("match"))
                assert r["say"].startswith(f"No venue called '{q}' is known near here.") and r["hint"].startswith("No venue called"), r["say"]
            else:
                assert "hint" in r and "was not recognised as a venue near here" in r["hint"], (q, r.get("hint"))
        assert not geo_calls, "a bare name (or a name after 'at') is never sent to the geocoder"
        # an explicit place the geocoder puts on another continent is refused (FiDi -> DR Congo), with a hint
        venues_stub.geocode_place = lambda text, near=None: geo_calls.append((text, near)) or (-4.3, 15.3, "Fidi, Kinshasa, DR Congo")
        r = S.search(*SD, when=local(SD, 17), intent="lunch under $10 in FiDi")
        assert "moved_from" not in r["location"] and abs(r["location"]["lat"] - SD[0]) < 1e-4, r["location"]
        assert geo_calls[-1] == ("FiDi", (SD[0], SD[1])), "the geocoder is given the caller's position as bias"
        assert r["hint"] == "'FiDi' was not found as a place near here, so this is for your position."
        # ... unless the words name a city themselves
        venues_stub.geocode_place = lambda text, near=None: {"lat": PHX[0], "lon": PHX[1], "label": "Phoenix, AZ", "kind": "city",
                                                             "ambiguous": False, "alternatives": []}
        r = S.search(*SD, when=local(SD, 17), intent="happy hour in Phoenix")
        assert r["location"]["label"] == "Phoenix, AZ" and r["location"]["tz"] == "America/Phoenix"
        # ambiguous ("Capitol Hill": Seattle or DC) with a position sent: never a 400. The place reading is dropped,
        # the answer is for the caller's position, and the hint lists the readings
        venues_stub.geocode_place = lambda text, near=None: {
            "lat": 47.62, "lon": -122.32, "label": "Capitol Hill, Seattle, WA", "ambiguous": True,
            "alternatives": [{"label": "Capitol Hill, Seattle, WA", "lat": 47.62, "lon": -122.32},
                             {"label": "Capitol Hill, Washington, DC", "lat": 38.89, "lon": -77.0}]}
        r = S.search(*SD, when=local(SD, 17), intent="drinks in Capitol Hill")
        assert "moved_from" not in r["location"] and r["deals"], "searched where the caller is"
        assert r["hint"].startswith("'Capitol Hill' could be more than one place (Capitol Hill, Seattle, WA; Capitol Hill, "
                                    "Washington, DC); this is for your position."), r["hint"]
        # exactly one reading is not an ambiguity: it is used (round 3: a 400 that listed a single alternative)
        one = {"lat": None, "lon": None, "label": None, "ambiguous": True,
               "alternatives": [{"label": "Soho, London", "lat": 51.513, "lon": -0.136}]}
        g = S._geo_result(one)
        assert g["ambiguous"] is False and g["label"] == "Soho, London" and g["lat"] == 51.513 and g["alternatives"] == []
        same = {"lat": 51.513, "lon": -0.136, "label": "Soho, London", "ambiguous": True,
                "alternatives": [{"label": "Soho, London", "lat": 51.513, "lon": -0.136}]}
        assert S._geo_result(same)["ambiguous"] is False
        # the tuple shape of today's geocoder still works
        assert S._geo_result((1.0, 2.0, "X")) == {"lat": 1.0, "lon": 2.0, "label": "X", "ambiguous": False, "alternatives": [], "kind": None}
    finally:
        venues_stub.geocode_place = lambda text: None
        del venues_stub.places_near


def test_chains_have_their_own_section_and_cold_areas_say_so():
    base = (35.0000, -106.6000)                         # a cold area: only chain stores with brand deals
    vs, ds = [], []
    for i, (bk, name, title) in enumerate([("mcd", "McDonald's", "$5 Meal Deal"), ("wen", "Wendy's", "Free fries with any purchase"),
                                           ("dom", "Domino's", "Half off any pizza"), ("tb", "Taco Bell", "$1 off any combo")]):
        vs.append(venue(base, 100 + 60 * i, 40, name, brand=bk, oh="24/7"))
        con.execute("INSERT OR REPLACE INTO brands (brand_key, name, n_venues) VALUES (?,?,1)", (bk, name))
        ds.append(deal(None, title, scope="brand", brand=bk, start=None, end=None, dayparts=(), cats=("food",), deal_type="special"))
    vs.append(venue(base, 300, 300, "Unsearched Local"))
    con.commit()
    key = (round(base[0], 2), round(base[1], 2))
    COV["reply"][key] = "real"                        # nobody has read it: no site read
    try:
        r = S.search(*base, when=local(base, 13))   # pinned: unpinned it failed before the offers open (8am PT)
        assert r["coverage"]["status"] == "partial" and r["coverage"]["only_chains"] is True
        # (2026-12-20, rank.chain_room) a sparse area's chain rows fill `deals` (one per chain) instead of waiting in
        # the `chains` section: all four are on now, so all four are rows
        assert len(r["deals"]) == 4 and all(d["chain"] for d in r["deals"]) and not r.get("chains"), r["deals"]
        assert len({d.get("brand") or d["venue"]["name"] for d in r["deals"]}) == 4
        assert r["say"].startswith("Local spots here have not been checked; chain offers: "), r["say"]
        assert "search" not in r["say"].lower(), r["say"]
        assert "next" not in r, "everything known is on this page"
        # (2026-12-22) a happy-hour page of nothing but chain fill says so first; the same when a local row leads it
        hh = S.search(*base, when=local(base, 17), intent="happy hour")
        assert len(hh["deals"]) == 4 and hh["say"].startswith("All 4 listed are chain deals, not happy hours. "), hh["say"]
        # once local deals exist they lead; THE chain rule's two-row cap holds where locals are plentiful (2026-11-19),
        # and here, one local deal known, the four chain offers fill the page behind it (2026-12-20)
        d = deal(vs[-1], "$5 drafts and $3 tacos", cats=("drinks", "food"))
        ds.append(d)
        con.commit()
        COV["reply"][key] = "fresh"
        r = S.search(*base, when=local(base, 17))
        assert r["deals"][0]["title"] == "$5 drafts and $3 tacos" and "chain" not in r["deals"][0]
        assert "only_chains" not in r["coverage"] and sum(1 for x in r["deals"] if x.get("chain")) == 4 and not r.get("chains")
        hh = S.search(*base, when=local(base, 17), intent="happy hour")
        assert hh["say"].endswith(" The last 4 listed are chain deals, not happy hours."), hh["say"]
        old = R.CHAIN_FILL_LOCALS
        R.CHAIN_FILL_LOCALS = 1                   # the same area counted as plentiful: the cap of 2 as before
        try:
            r = S.search(*base, _now=local(base, 17))
            timed = S.search(*base, when=local(base, 17))
        finally:
            R.CHAIN_FILL_LOCALS = old
        assert sum(1 for x in timed["deals"] if x.get("chain")) == 4, "(2026-12-22) an ask that names a time is filled"
        assert r["deals"][0]["title"] == "$5 drafts and $3 tacos"
        assert sum(1 for x in r["deals"] if x.get("chain")) == 2 and not r.get("chains"), r["deals"]
    finally:
        del COV["reply"][key]
        for d in ds:
            con.execute("DELETE FROM deals WHERE deal_id=?", (d,))
        for v in vs:
            con.execute("DELETE FROM venues WHERE venue_id=?", (v,))
        con.commit()


def test_a_later_deal_farther_out_beats_only_another_days_close_by():
    """(2026-12-22) "happy hour tonight" with only tomorrow's deals close by: one from 9pm today, 2 km out, is the answer."""
    b = (36.4000, -106.9000)
    near, far = venue(b, 100, 50, "Tomorrow Bar", oh="24/7"), venue(b, 2000, 100, "Tonight Bar", oh="24/7")
    wd = datetime.fromisoformat(local(b, 19)).weekday()
    ds = [deal(near, "$5 happy hour drafts", days=[(wd + 1) % 7], start="16:00", end="18:00"),
          deal(far, "$4 happy hour drafts", days=[wd], start="21:00", end="23:00")]
    con.commit()
    try:
        r = S.search(*b, _now=local(b, 13), intent="happy hour tonight", discover=False)
        assert [d["title"] for d in r["deals"]] == ["$4 happy hour drafts"], [(d["title"], d["when"]) for d in r["deals"]]
    finally:
        for d in ds:
            con.execute("DELETE FROM deals WHERE deal_id=?", (d,))
        for v in (near, far):
            con.execute("DELETE FROM venues WHERE venue_id=?", (v,))
        con.commit()


def test_us_chain_offers_do_not_cross_the_border():
    london = (51.5136, -0.1365)
    old_tz = venues_stub.tz_of
    venues_stub.tz_of = lambda lat, lon: "Europe/London" if lat > 50 else old_tz(lat, lon)
    v = venue(london, 50, 50, "McDonald's", brand="mcd_uk_test", oh="24/7")
    v2 = venue(london, 80, 20, "Soho Local")
    d = deal(None, "$8 Quarter Pounder with Cheese meal", scope="brand", brand="mcd_uk_test", start=None, end=None, dayparts=(),
             cats=("food",), deal_type="price_point", items=[{"name": "Quarter Pounder meal", "price": 8}])
    d2 = deal(v2, "2-for-1 cocktails and two bar bites for £10", items=[{"name": "two bar bites", "price": 10}])
    con.commit()
    try:
        assert S.country_for(*london, "Europe/London") == "XX" and S.country_for(*SD, "America/Los_Angeles") == "US"
        venues_stub.country_of = lambda lat, lon: "GB"
        assert S.country_for(*london, "Europe/London") == "GB", "venues.country_of is used when it exists"
        del venues_stub.country_of
        r = S.search(*london, when=local(SD, 17)[:11] + "17:30:00")
        # (2026-11-27, atlas/scope.py) the scope is the 50 US states and DC: neither the US chain's offer nor the
        # London venue's own deal is served there, and the answer says why
        assert titles(r) == [], titles(r)
        assert "50 US states and DC" in r.get("hint", ""), r.get("hint")
    finally:
        venues_stub.tz_of = old_tz
        for x in (d, d2):
            con.execute("DELETE FROM deals WHERE deal_id=?", (x,))
        for x in (v, v2):
            con.execute("DELETE FROM venues WHERE venue_id=?", (x,))
        con.commit()


@_third_party_local_off
def test_trust_labels_listed_and_the_venues_local_date():
    v = venue(SD, 30, 30, "Listed Lounge")
    d = store.upsert_deal(con, {"scope": "venue", "venue_id": v, "title": "$4 drafts and $6 wine", "deal_type": "happy_hour",
                                "start_time": "16:00", "end_time": "19:00", "trust": "reported"},
                          {"daypart": ["happy_hour"], "category": ["drinks"]},
                          [{"url": "https://blog.example/listed-lounge", "host": "blog.example", "kind": "editorial",
                            "quote": "$4 drafts", "page_confirmed": 1},
                           {"url": "https://listedlounge.example/hh", "host": "listedlounge.example", "kind": "venue_site",
                            "quote": "$4 drafts", "page_confirmed": 0}])
    # checked at 03:30 UTC on Nov 10 = 7:30pm on Nov 9 in San Diego
    con.execute("UPDATE deals SET last_checked='2026-11-10T03:30:00+00:00', last_confirmed=NULL WHERE deal_id=?", (d,))
    con.execute("UPDATE deals SET last_checked='2026-11-10T03:30:00+00:00', last_confirmed='2026-11-10T03:30:00+00:00' "
                "WHERE deal_id=?", (IDS["oysters"],))
    con.commit()
    try:
        r = S.search(*SD, when="2026-11-10T17:00:00", _now="2026-11-10T17:00:00", limit=25)
        row = next(x for x in r["deals"] if x["id"] == d)
        # (H2) no "listed" tier: the label names the third-party page we read, never the owner page we could not check
        assert row["trust"] == "reported" and row["trust_label"].startswith("Reported by blog.example, Nov 9"), row
        assert row["why"]["trust"] == 0.78 and row["last_checked"] == "2026-11-09"
        assert row["sources"] == ["https://blog.example/listed-lounge"], row["sources"]
        top = next(x for x in r["deals"] if x["id"] == IDS["oysters"])
        assert top["trust_label"] == "On the venue's site, checked Nov 9" and top["last_checked"] == "2026-11-09", top
        rep = next(x for x in r["deals"] if x["title"] == "$4 pints")
        assert rep["trust"] == "reported" and rep["trust_label"].startswith("Reported by blog.example") and rep["why"]["trust"] == 0.78
        assert "age_note" not in row and "age_note" not in top, "checked inside the 7-day window: no age mark"
        # a week and a day later the routine 7-day refresh is due, not missed: no mark yet (PR #2 review)
        r = S.search(*SD, when="2026-11-17T17:00:00", _now="2026-11-17T17:00:00", limit=25)
        seen = [x for x in r["deals"] + r.get("also", []) if x["id"] in (d, IDS["oysters"])]
        assert seen and not any("age_note" in x for x in seen), seen
        # past 9 days, unchecked since: every shape (lean, slim, find) says when it was last checked
        con.execute("UPDATE deals SET last_checked='2026-11-08T03:30:00+00:00', last_confirmed=NULL WHERE deal_id=?", (d,))
        con.execute("UPDATE deals SET last_checked='2026-11-08T03:30:00+00:00', last_confirmed='2026-11-08T03:30:00+00:00' "
                    "WHERE deal_id=?", (IDS["oysters"],))
        con.commit()
        r = S.search(*SD, when="2026-11-17T17:00:00", _now="2026-11-17T17:00:00", limit=25)
        old = [x for x in r["deals"] + r.get("also", []) if x["id"] in (d, IDS["oysters"])]
        assert old and all(x["age_note"] == "last checked Nov 7" for x in old), old
        # a chain offer: marked past 48 hours, not at the daily refresh's 24
        now = datetime(2026, 11, 17, 17, tzinfo=timezone.utc)
        base = {"deal_id": "b1", "scope": "brand", "title": "Free fries with any order", "when": {}, "why": {}, "score": 0.5}
        for hours, marked in ((30, False), (50, True)):
            at = (now - timedelta(hours=hours)).isoformat()
            row = S._shape({**base, "last_checked": at, "last_confirmed": at}, [], {}, now=now)
            assert ("age_note" in row) == marked, (hours, row)
    finally:
        con.execute("DELETE FROM deals WHERE deal_id=?", (d,))
        con.execute("DELETE FROM evidence WHERE deal_id=?", (d,))
        con.execute("DELETE FROM venues WHERE venue_id=?", (v,))
        con.commit()


def test_one_response_one_order_whatever_the_limit():
    """default 8 was not the top 8 of limit=25; limit=2 dropped the #2 of limit=3; order disagreed with score."""
    full = S.search(*SD, when=local(SD, 17), limit=25)
    ids = [d["id"] for d in full["deals"]]
    for limit in (1, 2, 3, 5, 8, 12):
        got = [d["id"] for d in S.search(*SD, when=local(SD, 17), limit=limit)["deals"]]
        assert got == ids[:limit], (limit, got, ids[:limit])
    keys = [(d["rank_tier"], -d["score"]) for d in full["deals"]]
    assert keys == sorted(keys), [(d["rank_tier"], d["score"], d["title"]) for d in full["deals"]]
    for q in ("happy hour", "tacos", "drinks under $6"):
        a = [d["id"] for d in S.search(*SD, when=local(SD, 17), intent=q, limit=25)["deals"]]
        assert [d["id"] for d in S.search(*SD, when=local(SD, 17), intent=q, limit=2)["deals"]] == a[:2], q


def test_a_point_in_the_sea_is_no_venues_not_partial():
    # (review of #76) the open Pacific is outside the 50 states and DC, so it answers out_of_scope; the empty-map rule
    # is checked on an empty point inside the scope (the Great Salt Lake, Utah)
    from dealfinder.atlas import scope
    assert S.search(30.0, -140.0, discover=False)["coverage"]["status"] == "out_of_scope"
    sea = (41.0500, -112.5500)
    assert scope.in_us(*sea)
    venues_stub.tiles_within = lambda lat, lon, radius_m: ["t1", "t2"]
    venues_stub._open_ocean = lambda tile: tile == "t2"
    con.execute("INSERT OR REPLACE INTO venue_tiles (tile, fetched_at, n, status) VALUES ('t1', ?, 0, 'ok')", (store.now_iso(),))
    con.commit()
    try:
        assert S.map_state(*sea, 1600) == "empty"
        r = S.search(*sea, discover=False)                 # a graph-only read of a never-searched point: still "no venues"
        assert r["coverage"]["status"] == "no_venues" and "note" not in r["coverage"], r["coverage"]
        assert r["say"].startswith("There are no restaurants, cafes or bars on the map"), r["say"]
        con.execute("DELETE FROM venue_tiles WHERE tile='t1'")
        con.commit()
        assert S.map_state(*sea, 1600) == "unknown", "a tile that was never loaded is not 'empty'"
        r = S.search(*sea, discover=False)
        assert r["coverage"]["status"] == "partial"
        # (2026-11-27) outside the local extract with Overpass off the map stays unloaded: said as such
        assert r["coverage"]["map"] == "not_loaded" and r["coverage"]["note"] == S.NO_MAP_NOTE, r["coverage"]
        assert r["say"] == S.NO_MAP_NOTE, r["say"]
        # (review of #83) venues found but a tile of the circle not loaded: the map is only partly there
        con.execute("INSERT OR REPLACE INTO venue_tiles (tile, fetched_at, n, status) VALUES ('t1', ?, 0, 'ok')",
                    (store.now_iso(),))
        con.commit()
        venues_stub.tiles_within = lambda lat, lon, radius_m: ["t1", "t3"]
        assert S._map_missing(*sea, 1600)
        venues_stub.tiles_within = lambda lat, lon, radius_m: ["t1", "t2"]
        assert not S._map_missing(*sea, 1600), "open ocean is not missing map"
    finally:
        del venues_stub.tiles_within, venues_stub._open_ocean
        con.execute("DELETE FROM venue_tiles")
        con.commit()


def test_parallel_requests_do_not_queue_behind_the_request_log():
    """20 parallel requests ran 80x slower than sequential: each one committed a log row and waited its turn at
    SQLite's single writer. Reads no longer write; one background thread does, and the rows still arrive."""
    import threading
    import time as _t
    S.flush_writes()
    n0 = con.execute("SELECT COUNT(*) FROM requests").fetchone()[0]
    t0 = _t.monotonic()
    for _ in range(5):
        S.search(*SD, when=local(SD, 17))
    one = (_t.monotonic() - t0) / 5
    errs, out = [], []

    def go():
        try:
            out.append(len(S.search(*SD, when=local(SD, 17), client="par")["deals"]))
        except Exception as e:  # noqa: BLE001
            errs.append(e)

    th = [threading.Thread(target=go) for _ in range(20)]
    t0 = _t.monotonic()
    [t.start() for t in th]
    [t.join() for t in th]
    wall = _t.monotonic() - t0
    assert not errs and len(out) == 20 and all(out), errs
    assert wall < max(1.5, 20 * one * 4), f"20 parallel took {wall:.2f}s; one takes {one:.3f}s"
    S.flush_writes()
    assert con.execute("SELECT COUNT(*) FROM requests").fetchone()[0] == n0 + 25, "every request is still logged"
    assert con.execute("SELECT COUNT(*) FROM seen WHERE client=?", (store.client_key("par"),)).fetchone()[0] > 0



# ------------------------------------------------------------------ round 3 (2026-11-09): the serving problems the
# black-box testers found, one test each. Every area below is its own point, far from the fixtures above.

def _area(lat, lon):
    return (lat, lon)


def test_time_words_in_q_keep_coverage_honest():
    """13 of 13 asks with a time inside q ("friday 6pm drinks", the documented "Thursday 5:30pm drinks") came back
    `partial` with "The map lookup for this area failed": the parsed datetime was handed to the job queue, whose
    json.dumps raised (the queue was removed 2026-11-24; the time in the words still moves the answer)."""
    noon = on_weekday(SD, 1, 12)        # a Tuesday noon: every phrase below then names a later moment, whatever the real clock
    for q in ("friday 6pm drinks", "Thursday 5:30pm drinks", "tomorrow lunch", "drinks at 6pm", "saturday brunch"):
        r = S.search(*SD, intent=q, _now=noon)
        assert r["coverage"]["status"] == "fresh" and "not been checked" not in r["coverage"]["note"], (q, r["coverage"])
        assert "asked_at" in r["location"], (q, "the time in the words moved the answer")
    r = S.search(*SD, intent="friday 6pm drinks", _now=noon)
    assert r["location"]["local_time"][11:16] == "18:00" and datetime.fromisoformat(r["location"]["local_time"]).weekday() == 4


def test_time_in_q_read_on_a_pinned_clock_through_the_evening():
    """"drinks at 6pm" was read as now whenever the real clock was within 15 minutes of 6pm, both sides: at 5:50pm
    the answer was judged at 5:50 and a 3-6pm happy hour came back "on now" although it is over at the time asked
    about (and the suite failed every evening between 5:45 and 6:15). A time still ahead is that time; one that has
    just passed (up to 30 min) means now; a passed one beyond that is tomorrow."""
    pt = (34.30, -118.60)
    early = deal(venue(pt, 100, 0, "Early Bird Bar"), "$3 drafts before six", start="15:00", end="18:00")
    evening = deal(venue(pt, -100, 0, "Six O'Clock Lounge"), "$5 cocktails from six", start="18:00", end="21:00")
    con.commit()
    tue = lambda h, m=0: on_weekday(pt, 1, h, m)                                    # noqa: E731
    for h, m, day, moved in ((9, 0, 0, True), (17, 45, 0, True), (17, 59, 0, True), (18, 10, 0, False),
                             (18, 30, 0, False), (18, 45, 1, True), (23, 30, 1, True)):
        now = datetime.fromisoformat(tue(h, m))
        r = S.search(*pt, intent="drinks at 6pm", _now=tue(h, m))
        loc, ctx = r["location"], (f"{h}:{m:02d}", r["location"])
        t = datetime.fromisoformat(loc["local_time"]).replace(tzinfo=None)
        assert loc["asked_at"][:16] == tue(h, m)[:16] if moved else "asked_at" not in loc, ctx
        if moved:
            assert t == (now + timedelta(days=day)).replace(hour=18, minute=0), ctx
        else:
            assert t == now, ("a 6pm that has just passed is now", ctx)
        st = {(early if d["title"].startswith("$3 drafts") else evening if d["title"].startswith("$5 cocktails") else d["id"]):
              d["when"]["status"] for d in r["deals"]}
        if moved:
            assert st.get(evening) in ("on_now", "on_then"), ("on at 6pm", ctx, st)
            assert st.get(early) not in ("on_now", "on_then"), ("3-6pm is over at 6pm", ctx, st)
        else:
            assert st.get(evening) == "on_now" and st.get(early) not in ("on_now", "on_then"), (ctx, st)


def test_when_takes_plain_words_and_says_its_range_honestly():
    tz = ZoneInfo("America/Los_Angeles")
    now = datetime(2026, 11, 9, 20, 30, tzinfo=tz)                     # a Monday evening
    W = lambda w: S.parse_when(w, tz, now).strftime("%a %Y-%m-%d %H:%M")   # noqa: E731
    assert W("thursday 5pm") == "Thu 2026-11-12 17:00" and W("Thursday 5:30pm") == "Thu 2026-11-12 17:30"
    assert W("tomorrow 8am") == "Tue 2026-11-10 08:00" and W("friday 6pm") == "Fri 2026-11-13 18:00"
    assert W("tonight") == "Mon 2026-11-09 20:30", "tonight, said at night, is now"
    assert W("monday 9am") == "Mon 2026-11-16 09:00", "a weekday whose time has passed today is next week"
    assert W("in 2 hours") == "Mon 2026-11-09 22:30" and W("tomorrow lunch") == "Tue 2026-11-10 12:30"
    assert S.parse_when("now", tz, now) is None and S.parse_when("today", tz, now) is None
    assert W("2026-11-12T17:30") == "Thu 2026-11-12 17:30" and W("2026-11-12T17:30:00-08:00") == "Thu 2026-11-12 17:30"
    for bad in ("soonish", "2026-13-45T99:00", "blue"):
        try:
            S.parse_when(bad, tz, now)
            raise AssertionError(bad)
        except S.BadRequest as e:
            assert "plain words" in str(e) and "thursday 5pm" in str(e), str(e)
    # the range error names the moment it rejected and both ends with their times (it said "between 2026-11-08
    # and ..." while rejecting 2026-11-08T18:00)
    try:
        S.parse_when("2026-11-08T18:00", tz, now)
        raise AssertionError("more than a day back")
    except S.BadRequest as e:
        assert "2026-11-08T18:00 is not between 2026-11-08T20:30 and 2026-11-23T20:30 local time" in str(e), str(e)
    r = S.search(*SD, when="thursday 5pm")
    assert r["location"]["local_time"][11:16] == "17:00" and r["next"]["when"][11:16] == "17:00"


def test_short_venue_names_are_matched_before_anything_else():
    """"OTB", "Bua", "Draught 55" were ignored and the default list returned: short names failed a length rule, and
    "Draught" was read as the word for beer."""
    base = _area(36.0, -115.2)
    names = {"OTB": "$4 wells", "Bua": "$9 pad thai lunch", "Draught 55": "$5 pints", "Tacos": "$2 tacos", "Filler Bar": "$3 drafts"}
    for i, (n, t) in enumerate(names.items()):
        deal(venue(base, 100 + 150 * i, 50, n), t)
    con.commit()
    for q, want in (("OTB", "OTB"), ("otb happy hour", "OTB"), ("Bua", "Bua"), ("Draught 55", "Draught 55"), ("draught 55 deals", "Draught 55")):
        r = S.search(*base, when=local(base, 17), intent=q)
        assert r.get("match", {}).get("venue") == want and r["deals"][0]["venue"]["name"] == want, (q, r.get("match"), titles(r))
        assert r["deals"][0]["rank_tier"] == R.TIER_FOCUS and "hint" not in r
    r = S.search(*base, when=local(base, 17), intent="tacos")
    assert "match" not in r and titles(r) == ["$2 tacos"], "a food word is an item ask, even when a venue is called that"
    r = S.search(*base, when=local(base, 17), intent="draught")
    assert "match" not in r, "the beer word alone is not the venue"


def test_repeat_asks_from_one_client_lead_with_new_deals():
    """4 identical asks with client=<id> kept the same top 4-6 (10-17 unique of 32 rows). Deals a client was shown
    within the day now give way to on-now deals that are new to them; when nothing new is on they come back
    marked `shown_before`; a strong one shown before is kept in `again`."""
    base = _area(36.3, -115.2)
    for i in range(12):
        deal(venue(base, 60 * (i + 1), 0, f"Repeat Bar {i}"), "$1 oysters, $3 drafts" if i == 0 else f"${4 + i % 3} drafts and $3 tacos",
             cats=("drinks", "food"))
    con.commit()
    asks = [S.search(*base, when=local(base, 17), limit=4, client="agent-7") for _ in range(4)]
    ids = [[d["id"] for d in r["deals"]] for r in asks]
    assert len({i for page in ids[:3] for i in page}) == 12, ("three asks, twelve different deals", ids)
    assert all(not d.get("shown_before") for r in asks[:3] for d in r["deals"])
    assert [d["rank_tier"] for d in asks[0]["deals"]] == [R.TIER_NOW_NEAR] * 4
    # the best deal of the first ask is not lost: it rides along, apart from the list
    assert asks[1]["again"][0]["title"] == "$1 oysters, $3 drafts" and asks[1]["again"][0]["shown_before"] is True
    assert "Still on from before: $1 oysters, $3 drafts at Repeat Bar 0" in asks[1]["say"], asks[1]["say"]
    assert "again" not in asks[0]
    # the fourth ask: everything on has been shown. It is served again, marked, and the say describes what is on
    # (2026-11-19, seed 6: "Nothing new since you last asked" read as "nothing is on" beside rows that were on)
    last = asks[3]
    assert all(d["shown_before"] and d["rank_tier"] == R.TIER_SHOWN for d in last["deals"]), last["deals"]
    assert not last["say"].startswith("Nothing"), last["say"]
    assert last["say"].startswith(last["deals"][0]["title"]) and "on now" in last["say"].split(".")[0], last["say"]
    assert last["worth_mentioning"] is False and "shown before" in last["say"]
    # another client, and no client, are untouched
    assert [d["id"] for d in S.search(*base, when=local(base, 17), limit=4, client="agent-8")["deals"]] == ids[0]
    assert [d["id"] for d in S.search(*base, when=local(base, 17), limit=4)["deals"]] == ids[0]
    S.flush_writes()


def test_when_only_chains_are_known_the_answer_says_so():
    """Chula Vista led with a Wendy's app code, then Domino's, and read like a searched, understood area."""
    base = _area(36.6, -115.2)
    for i, (bk, name, title) in enumerate([("kfcx", "KFC X", "$5 Meal Deal"), ("popx", "Pop X", "Half off any pizza")]):
        venue(base, 100 + 60 * i, 40, name, brand=bk, oh="24/7")
        con.execute("INSERT OR REPLACE INTO brands (brand_key, name, n_venues) VALUES (?,?,1)", (bk, name))
        deal(None, title, scope="brand", brand=bk, start=None, end=None, dayparts=(), cats=("food",), deal_type="special")
    local_v = venue(base, 300, 300, "Quiet Local")
    con.commit()
    r = S.search(*base, when=local(base, 17))
    cov = r["coverage"]
    assert cov["status"] == "fresh" and cov["only_chains"] is True and cov["local_deals"] == 0 and cov["venues"] == 3, cov
    assert "Small places often post specials only in-store" in cov["note"] and "not proof" not in cov["note"], cov["note"]
    assert r["say"].startswith("No local deals found here yet; chain offers: "), r["say"]
    assert r["worth_mentioning"] is False
    # a local deal that is only on later: the chain offer may lead, and the say explains why and names the local one
    deal(local_v, "$5 drafts and $3 tacos", start="21:00", end="23:00", cats=("drinks", "food"))
    con.commit()
    r = S.search(*base, when=local(base, 17))
    assert r["deals"][0].get("chain") is True and "only_chains" not in r["coverage"] and r["coverage"]["local_deals"] == 1
    assert r["say"].startswith("Half off any pizza at Pop X (on now until midnight"), r["say"]
    assert "$5 drafts and $3 tacos at Quiet Local (today 9-11pm" in r["say"], r["say"]
    # a local deal that is on: it leads, plainly
    deal(venue(base, -200, 100, "Open Local"), "$4 drafts and $2 tacos", cats=("drinks", "food"))
    con.commit()
    r = S.search(*base, when=local(base, 17))
    assert r["deals"][0]["venue"]["name"] == "Open Local" and r["say"].startswith("$4 drafts and $2 tacos at Open Local")


def test_one_business_under_two_names_is_served_once():
    """The Whiskey / The Whiskey on Grand, Fools Gold / Fools Gold NYC, Eureka / Eureka! Austin: one bar mapped twice
    under two names was served twice."""
    base = _area(37.2, -115.2)
    a = deal(venue(base, 100, 0, "Eureka"), "$10 martinis")
    b = deal(venue(base, 108, 6, "Eureka! Austin"), "$10 martinis all day Monday", start=None, end=None)
    deal(venue(base, 300, 0, "The Whiskey"), "$5 drafts and $3 tacos", cats=("drinks", "food"))
    deal(venue(base, 305, 5, "The Whiskey on Grand"), "$6 drafts")
    deal(venue(base, 1300, 0, "Eureka Springs Cafe"), "$4 drafts")            # same first word, 1.2 km away: another place
    deal(venue(base, 500, 0, "The Bar"), "$3 wells")
    deal(venue(base, 505, 0, "The Bar Next Door"), "$4 wells")                # "The Bar" is all generic words: no merge
    con.commit()
    r = S.search(*base, when=local(base, 17), limit=25)
    names = [d["venue"]["name"] for d in r["deals"]]
    assert sum(n.startswith("Eureka") and "Springs" not in n for n in names) == 1, names
    assert sum(n.startswith("The Whiskey") for n in names) == 1 and "Eureka Springs Cafe" in names, names
    assert {"The Bar", "The Bar Next Door"} <= set(names), names
    # ... and its twin is not a "different place" on the next page either
    shown = [d["id"][:8] for d in r["deals"]]
    nxt = S.search(*base, when=local(base, 17), limit=25, exclude=shown)
    assert all(d["rank_tier"] == R.TIER_REPEAT for d in nxt["deals"]), [(d["venue"]["name"], d["rank_tier"]) for d in nxt["deals"]]
    assert R.same_business((("fools", "gold"), 40.0, -73.0), (("fools", "gold", "nyc"), 40.0001, -73.0001))
    assert not R.same_business((("fools", "gold"), 40.0, -73.0), (("fools", "gold", "nyc"), 40.01, -73.0))
    assert a != b


def test_served_titles_drop_extraction_notes_and_prices_carry_their_currency():
    assert S.tidy_title("$1.25 wings, Monday 5-10pm (wing night, dated Monday November 9)") == "$1.25 wings"
    assert S.tidy_title("Half-price burgers on the Dinner Specials graphic", False) == "Half-price burgers"
    assert S.tidy_title("$5 margaritas, as shown on their Instagram post", False) == "$5 margaritas"
    assert S.tidy_title("$9 pizza on the patio", False) == "$9 pizza on the patio", "a real place in the deal is kept"
    base = _area(37.5, -115.2)
    deal(venue(base, 100, 0, "Maple Pub"), "$8 pints and $12 poutine", currency="cad", cats=("drinks", "food"),
         items=[{"name": "$8 pint", "price": 8}, {"name": "poutine", "price": 12}])
    deal(venue(base, 200, 0, "Dollar Pub"), "$6 pints", currency="usd")
    con.commit()
    r = S.search(*base, when=local(base, 17), fields="full")
    ca = next(d for d in r["deals"] if d["venue"]["name"] == "Maple Pub")
    assert ca["title"] == "CA$8 pints and CA$12 poutine" and ca["currency"] == "CAD", ca["title"]
    assert ca["items"][0]["name"] == "CA$8 pint"
    us = next(d for d in r["deals"] if d["venue"]["name"] == "Dollar Pub")
    assert us["title"] == "$6 pints" and "currency" not in us
    assert "CA$8 pints and CA$12 poutine at Maple Pub" in r["say"], r["say"]


def test_item_asks_fit_the_item_and_venue_matches_are_labelled():
    base = _area(37.8, -115.2)
    deal(venue(base, 100, 0, "Kiwi Eats"), "$10 cocktails, $7 select beers", items=[{"name": "cold brew martini, margarita", "price": 10},
                                                                                   {"name": "select beers", "price": 7}])
    deal(venue(base, 150, 0, "Bean Scene"), "$3 lattes before work", cats=("coffee",), dayparts=("breakfast", "happy_hour"))
    deal(venue(base, 200, 0, "Docks Oyster Bar"), "Docks Oyster Bar happy hour: $1 off drafts")
    deal(venue(base, 250, 0, "Riki Sushi", cuisine="sushi"), "Half off appetizers at the bar", cats=("food",))
    deal(venue(base, 260, 0, "BBF", cuisine="japanese"), "50% off all sake")                 # drinks: never a sushi deal
    deal(venue(base, 270, 0, "Bar Belly", cuisine="oyster;pizza"), "$5 wings", cats=("food",))     # another dish: not pizza
    deal(venue(base, 300, 0, "Lucrezia"), "Bar happy hour: oysters, arancini, calamari", cats=("food",),
         items=[{"name": "oysters", "price": 2}, {"name": "margherita pizza", "price": 9}])
    deal(venue(base, 350, 0, "Chain Sushi", brand="sushichain", cuisine="sushi"), "x", scope="venue")
    con.commit()
    go = lambda q: S.search(*base, when=local(base, 17), intent=q)       # noqa: E731
    r = go("coffee")
    assert titles(r) == ["$3 lattes before work"], ("a cold brew martini is a cocktail", titles(r))
    r = go("oysters")
    assert r["deals"][0]["venue"]["name"] == "Lucrezia" and "note" not in r["deals"][0], titles(r)
    # round 4: "venue match" rows padded item asks (a sake deal for sushi, $1 oysters for pizza, drafts for oysters).
    # Only a food deal that names no other dish, at a place of that kind, may stand in; and after direct matches
    assert "Docks Oyster Bar" not in [d["venue"]["name"] for d in r["deals"]], "a drafts deal is not an oyster deal"
    r = go("sushi")
    # (2026-12-04, strict item relevance) a deal at a sushi place that names no sushi is not in `deals` any more: it
    # is offered apart, labelled as not sushi (here among the alternatives, since nothing fits)
    assert r["deals"] == [] and r["say"].startswith("No sushi deals found near "), (titles(r), r["say"])
    riki = [a for a in (r.get("alternatives") or []) + (r.get("nearby_other") or []) if a["venue"]["name"] == "Riki Sushi"]
    assert riki and riki[0]["label"].startswith(("not sushi: ", "does not name sushi: ")), r.get("alternatives")
    r = go("pizza")
    assert titles(r) == ["$9 margherita pizza (part of: Bar happy hour: oysters, arancini, calamari)"], titles(r)
    assert r["deals"][0]["matched_item"] == {"name": "margherita pizza", "price": 9.0}
    assert r["say"].split(" at Lucrezia")[0].endswith("$9 margherita pizza (part of: Bar happy hour: oysters, arancini, calamari)"), r["say"]
    r = go("sushi under $10")
    assert r["deals"] == [] and r["also"][0]["note"] == "price not listed", "a venue match has no price for the item"


def test_price_caps_are_strict_on_what_was_asked_for():
    base = _area(38.1, -115.2)
    mk = lambda i, title, **kw: deal(venue(base, 80 * i, 0, f"Cap {i}"), title, **{"cats": ("food",), **kw})   # noqa: E731
    mk(1, "2+ stuffed crust pizzas at $10.99 each", items=[{"name": "stuffed crust pizza", "price": 10.99}, {"name": "the domino pizza", "price": 5.99}])
    mk(2, "$10 pizza night")
    mk(3, "$8 pizza and a soda")
    mk(4, "$18 pitchers", cats=("drinks",), items=[{"name": "pitcher", "price": 18}, {"name": "well shot", "price": 4}])
    mk(5, "$0 delivery fee on any order", items=[{"name": "delivery fee", "price": 0}], start=None, end=None)
    mk(6, "$5 drafts, $18 pitchers", cats=("drinks",))
    con.commit()
    go = lambda q: titles(S.search(*base, when=local(base, 17), intent=q, limit=25))       # noqa: E731
    assert go("pizza under $10") == ["$8 pizza and a soda"], go("pizza under $10")
    assert set(go("pizza $10 or less")) == {"$8 pizza and a soda", "$10 pizza night"}
    assert set(go("pizza up to $11")) == {"$8 pizza and a soda", "$10 pizza night", "2+ stuffed crust pizzas at $10.99 each"}
    under = go("under $10")
    assert set(under) == {"$8 pizza and a soda", "$5 drafts, $18 pitchers"}, under
    i = I.parse("pizza under $10", datetime.now(ZoneInfo("America/Los_Angeles")))
    assert i["max_price"] == 10 and i["max_price_strict"] is True
    assert I.parse("$5 beer", datetime.now(ZoneInfo("America/Los_Angeles")))["max_price_strict"] is False


def test_days_not_listed_is_never_the_lead_while_something_certain_exists():
    base = _area(38.4, -115.2)
    deal(venue(base, 50, 0, "Maybe Bar"), "$2 drafts, $1 oysters", basis=("special_price", "days_unstated"), cats=("drinks", "food"))
    con.commit()
    r = S.search(*base, when=local(base, 17))
    d = r["deals"][0]
    # (2026-12-15) `window`: where its hours stand on the clock, served (it was dropped; Ridge Grill read "another time")
    assert d["when"] == {"text": "4-7pm, days not listed", "status": "unconfirmed", "hedged": True,
                         "window": "now", "schedule": "4-7pm, days not listed"}, d["when"]
    # (2026-12-14) next door it is in the NOW tier, worded as what it is (days not listed)
    assert d["rank_tier"] == R.TIER_NOW and r["worth_mentioning"] is False, (d["rank_tier"], r.get("worth_mentioning"))
    assert r["say"].startswith("Nearby: $2 drafts, $1 oysters at Maybe Bar (4-7pm, days not "
                               "listed, 1 min walk)"), r["say"]
    assert "on now" not in r["say"].replace("on right now", "")
    # something certain later today: that leads the sentence
    deal(venue(base, 900, 0, "Sure Thing"), "$6 wings", start="21:00", end="23:00", cats=("food",))
    con.commit()
    r = S.search(*base, when=local(base, 17))
    assert r["say"] == ("Nearby: $2 drafts, $1 oysters at Maybe Bar (4-7pm, days not listed, 1 min walk). Next: $6 wings at "
                        "Sure Thing (today 9-11pm, 11 min walk)."), r["say"]
    # something certain on now, weaker and far: it outranks the days-unlisted deal next door
    deal(venue(base, 1400, 0, "Far But Sure"), "$7 drafts")
    con.commit()
    r = S.search(*base, when=local(base, 17))
    assert [x["venue"]["name"] for x in r["deals"]][:2] == ["Far But Sure", "Maybe Bar"]
    assert r["say"].startswith("$7 drafts at Far But Sure (on now until 7pm")


# ------------------------------------------------------------------ round 4

def test_venue_names_match_by_token_both_ways_and_unknown_names_say_so():
    """ "Riki", "Bub's", "Fish Shop" were not recognised; "Phebe's Tavern" found the map entry without deals; "Cafe
    Sevilla" was a coffee search; "Encontro North Park" matched North Park Beer Co; "happy hour in Pacific Beach" was
    answered "No deals known for Pacific Beach Fish Shop"."""
    base = _area(39.3, -115.2)
    riki = venue(base, 100, 0, "Riki Sushi", cuisine="sushi")
    deal(riki, "Buy 1 Sapporo, get 1 hot sake for $2")
    deal(venue(base, 200, 0, "Bub's At The Ballpark"), "$5 wells and $1 off drafts")
    deal(venue(base, 900, 0, "Pacific Beach Fish Shop"), "Thursday $1.25 oyster night", cats=("food",))
    venue(base, 300, 0, "Phebe’s Tavern")                                         # the map has it twice: this one has no deals
    deal(venue(base, 302, 0, "Phebes"), "$5 bottled beers, $6 drafts")
    venue(base, 400, 0, "North Park Beer Co")
    deal(venue(base, 500, 0, "Coin-Op Game Room"), "$5 wells and drafts")
    deal(venue(base, 600, 0, "U31"), "$4 wells and $5 drafts")
    deal(venue(base, 700, 0, "Bean Scene"), "$3 lattes", cats=("coffee",), dayparts=("breakfast", "happy_hour"))
    con.commit()
    go = lambda q: S.search(*base, when=local(base, 17), intent=q)       # noqa: E731
    for q, want, n in (("Riki", "Riki Sushi", 1), ("riki happy hour", "Riki Sushi", 1), ("Bub's", "Bub's At The Ballpark", 1),
                       ("deals at Fish Shop", "Pacific Beach Fish Shop", 1), ("Phebe's Tavern", "Phebes", 1), ("Phebe's", "Phebes", 1),
                       ("Coin-Op North Park", "Coin-Op Game Room", 1), ("U31", "U31", 1)):
        r = go(q)
        assert r.get("match") == {"venue": want, "deals": n}, (q, r.get("match"), r["say"])
        assert r["deals"][0]["venue"]["name"] == want and r["deals"][0]["rank_tier"] == R.TIER_FOCUS, (q, titles(r))
    # (2026-12-24) "fish shop" may as well be any fish shop: that venue's own deal stays on the page, marked
    assert ["if you meant Pacific Beach Fish Shop"] == [d["label"] for d in go("Fish Shop").get("also", []) if d.get("alt") == "if_you_meant"] or \
        "Pacific Beach Fish Shop" in [d["venue"]["name"] for d in go("Fish Shop")["deals"]]
    # a name we do not know is said first; no filter is read out of it ("Cafe" is not a coffee ask)
    for q in ("Cafe Sevilla", "Encontro North Park", "OTB"):
        r = go(q)
        assert r["match"] == {"venue": None, "unknown": q, "deals": 0}, (q, r.get("match"))
        assert r["say"].startswith(f"No venue called '{q}' is known near here. Nearby instead: "), r["say"]
        assert len(r["deals"]) >= 5 and "No deals known for" not in r["say"], (q, titles(r))
    # ask vocabulary is never a name, and a partial name must account for every unknown word
    assert "match" not in go("sushi") and "match" not in go("happy hour") and "match" not in go("live music happy hour")
    f = S.venue_focus
    vs = [{"venue_id": "a", "name": "Pacific Beach Fish Shop", "lat": 1.0, "lon": 1.0, "distance_m": 10},
          {"venue_id": "b", "name": "North Park Beer Co", "lat": 1.0, "lon": 1.0, "distance_m": 20}]
    assert f("happy hour in Pacific Beach", vs, []) is None, "after 'in', a place reading comes first"
    assert f("Encontro North Park", vs, []) is None and f("North Park Beer", vs, [])["name"] == "North Park Beer Co"
    assert f("Fish Shop", vs, []) is None and f("Fish Shop", vs, [], named=True)["name"] == "Pacific Beach Fish Shop" and f("fish tacos", vs, []) is None
    # (2026-11-18, the Bronx) a dish phrase is the dish, unless the ask names the venue: "fried chicken" read as
    # "Kennedy Fried Chicken" because "fried" was left over once "chicken" was taken
    kfc = vs + [{"venue_id": "k", "name": "Kennedy Fried Chicken", "lat": 1.0, "lon": 1.0, "distance_m": 30}]
    for q in ("fried chicken", "cheap fried chicken near me", "fried chicken deals for dinner"):
        assert f(q, kfc, []) is None, q
        assert "fried" not in I.leftover(q), q
    assert f("Kennedy Fried Chicken", kfc, [])["name"] == "Kennedy Fried Chicken" and f("kennedy", kfc, [])["name"] == \
        "Kennedy Fried Chicken"
    # with no position, the place named in q is where the search goes, and its words leave the ask
    from dealfinder import public as PUB
    seen = {}
    orig, PUB.resolve_place = PUB.resolve_place, lambda v, *a, **k: (base[0], base[1], "Pacific Beach, San Diego")
    try:
        orig_search, S.search = S.search, lambda *a, **k: seen.update(k) or {"location": {}, "deals": []}
        try:
            PUB.deals_near(q="happy hour in Pacific Beach")
        finally:
            S.search = orig_search
    finally:
        PUB.resolve_place = orig
    assert seen["intent"] == "happy hour" and seen["label"] == "Pacific Beach, San Diego", seen


def test_item_asks_are_not_padded_with_venue_matches():
    """Round 4: sushi / dumplings answers were 32 of 48 filler rows: a sake deal, $1 oysters at a "pizza" bar, a beer
    and a shot at a taqueria, a Taco Tuesday at a burger bar, and venues 2.4 km away across a river."""
    base = _area(39.6, -115.2)
    deal(venue(base, 100, 0, "BBF", cuisine="japanese"), "50% off all sake")
    deal(venue(base, 150, 0, "Bar Belly", cuisine="oyster;pizza"), "$1 oysters", cats=("food",))
    deal(venue(base, 200, 0, "Cantina Mayahuel", cuisine="mexican"), "$7 beer and a shot")
    deal(venue(base, 250, 0, "Burger Bar", cuisine="burger"), "Taco Tuesday: $3 tacos", cats=("food",))
    deal(venue(base, 300, 0, "Raku", cuisine="sushi"), "Lunch specials", cats=("food",), dayparts=("lunch", "happy_hour"))
    deal(venue(base, 350, 0, "Mondo Sushi"), "Half off appetizers", cats=("food",))
    deal(venue(base, 2000, 0, "Far Sushi", cuisine="sushi"), "20% off your bill", cats=("food",))
    deal(venue(base, 400, 0, "Roll House"), "$6 hand rolls, $8.50 sushi rolls", cats=("food",))
    deal(venue(base, 450, 0, "Chicken Pie Shop", cuisine="chicken;pot_pie"), "Rib day: $2 off a slice of pie with ribs", cats=("food",))
    con.commit()
    go = lambda q: S.search(*base, when=local(base, 17), intent=q, limit=25)       # noqa: E731
    r = go("sushi")
    got = [(d["venue"]["name"], d.get("note")) for d in r["deals"]]
    assert got[0] == ("Roll House", None), got                                    # the direct match first
    # round 8: Raku's bare "Lunch specials" (no terms) answers nothing, not even as a venue match
    # (2026-12-04, strict item relevance) the venue match is served apart, never in `deals`
    assert got[1:] == [], got
    assert [(d["venue"]["name"], d["label"]) for d in r.get("nearby_other") or []] == \
        [("Mondo Sushi", "does not name sushi: an appetizer deal at a place that serves it")], r.get("nearby_other")
    assert not any(g["group"] == "venue_match" for g in r["groups"]), r["groups"]
    for q, never in (("pizza", {"Bar Belly", "Chicken Pie Shop"}), ("tacos", {"Cantina Mayahuel"}), ("burger", {"Burger Bar"})):
        r = go(q)
        assert not never & {d["venue"]["name"] for d in r["deals"]}, (q, titles(r))
    r = go("pizza")
    assert r["deals"] == [] and r["say"].startswith("Found no pizza deal on "), r["say"]
    assert not r.get("also"), r.get("also")       # round 10: not padded with sake or oysters
    assert R.venue_match_ok(R.with_text_schedule({"title": "Half off appetizers", "tags": {}}), {"distance_m": 300}, ["sushi"])
    assert not R.venue_match_ok({"title": "Half off appetizers", "tags": {}}, {"distance_m": 2000}, ["sushi"]), "not beyond the normal radius"
    assert not R.venue_match_ok({"title": "50% off all sake", "tags": {}}, {"distance_m": 100}, ["sushi"])


@_third_party_local_off
def test_say_is_honest_about_third_parties_thin_areas_and_known_local_deals():
    base = _area(39.9, -115.2)
    rep = venue(base, 40, 0, "Jose's Courtroom")
    deal(rep, "$5 Estrellas, $5 house margaritas, $18 pitchers", trust="reported")
    deal(venue(base, 700, 0, "Queenstown Village"), "$7 draft beers, $10 shareables")
    con.commit()
    r = S.search(*base, when=local(base, 17))
    # only third parties report the nearest deal: the one confirmed on the venue's own site leads the list and `say`
    assert [d["venue"]["name"] for d in r["deals"]] == ["Queenstown Village", "Jose's Courtroom"], titles(r)
    assert r["say"].startswith("$7 draft beers, $10 shareables at Queenstown Village"), r["say"]
    row = r["deals"][1]
    assert row["third_party"] is True and row["rank_tier"] == R.TIER_NOW and "third_party" not in r["deals"][0]
    assert row["trust_label"].startswith("Reported by blog.example, Oct ") and \
        "check" not in row["trust_label"] and "not confirmed" not in row["trust_label"], row["trust_label"]
    assert "reported by another site" in r["say"], r["say"]
    # "Few ... deals near here" counts the whole answer, not the page: limit=1 in a busy area is not "few"
    r1 = S.search(*SD, when=local(SD, 8, 30), limit=1)
    rall = S.search(*SD, when=local(SD, 8, 30), limit=25)
    assert r1["say"].startswith("Few breakfast deals") == rall["say"].startswith("Few breakfast deals"), (r1["say"], rall["say"])
    # an item nobody offers, in an area where few local deals are known: not a flat "found no ... deals"
    r = S.search(*base, when=local(base, 17), intent="dumplings")
    assert r["deals"] == [] and "Few local deals are known here" in r["say"], r["say"]
    # chain-only answers: "none found here yet" only when no local deal is KNOWN (third tester: said in 12 of 19
    # cases where coverage.local_deals > 0)
    b2 = _area(40.2, -115.2)
    deal(venue(b2, 100, 0, "Local Later"), "$5 drafts", start="20:00", end="22:00", days=[5])      # known, not on today
    deal(venue(b2, 300, 0, "Burger Chain", brand="burgerchain"), "$5 meal deal all day", scope="brand", brand="burgerchain",
         deal_type="bundle", dayparts=("lunch", "dinner"), cats=("food",), start=None, end=None)   # (a meal, not a happy hour)
    con.execute("UPDATE venues SET opening_hours='24/7' WHERE name='Burger Chain'")
    con.commit()
    r = S.search(*b2, when=local(b2, 17), limit=1)
    assert r["coverage"]["local_deals"] == 1, r["coverage"]
    assert r["say"].startswith("The one local deal known here is not on right now; chain offers: $5 meal deal all day at Burger Chain"), r["say"]
    b3 = _area(40.5, -115.2)
    deal(venue(b3, 300, 0, "Burger Chain", brand="burgerchain"), "$5 meal deal all day", scope="brand", brand="burgerchain",
         deal_type="bundle", dayparts=("lunch", "dinner"), cats=("food",), start=None, end=None)   # (a meal, not a happy hour)
    con.execute("UPDATE venues SET opening_hours='24/7' WHERE name='Burger Chain'")
    con.commit()
    r = S.search(*b3, when=local(b3, 17))
    assert r["coverage"]["local_deals"] == 0 and r["say"].startswith("No local deals found here yet; chain offers: "), r["say"]


def test_places_one_reading_far_more_prominent_is_used_and_said_and_when_words_are_echoed():
    big = {"new york": 0.50, "los angeles": 0.48, "chicago": 0.46, "detroit": 0.42, "washington": 0.44, "seattle": 0.43}
    venues_stub._BIG_CITY = big
    alt = lambda *labels: {"ambiguous": True, "lat": 40.73, "lon": -74.0, "label": labels[0],       # noqa: E731
                           "alternatives": [{"label": x, "lat": 40.73 + i, "lon": -74.0} for i, x in enumerate(labels)]}
    wv = alt("West Village, New York, NY", "West Village, Chicago, IL", "West Village, Detroit, MI")
    assert S.prominent_alternative(S._geo_result(wv))["label"] == "West Village, New York, NY"
    fd = alt("Financial District, New York, NY", "Financial District, Los Angeles, CA", "Financial District, Toronto, ON")
    assert S.prominent_alternative(S._geo_result(fd))["label"] == "Financial District, New York, NY"
    assert S.prominent_alternative(S._geo_result(alt("Springfield, IL", "Springfield, MA", "Springfield, MO"))) is None
    assert S.prominent_alternative(S._geo_result(alt("Capitol Hill, Washington, DC", "Capitol Hill, Seattle, WA"))) is None
    from dealfinder import public as PUB
    # (round 12: a reading in the target market wins a tie, so the toss-up's readings sit where Springfields are)
    sp = {**alt("Springfield, IL", "Springfield, MA"), "lat": 39.8}
    sp["alternatives"] = [{**a, "lat": a["lat"] - 1.0, "lon": -89.6 + 17 * i} for i, a in enumerate(sp["alternatives"])]
    venues_stub.geocode_place = lambda text, near=None: wv if text == "West Village" else sp
    info = {}
    lat, lon, label = PUB.resolve_place("West Village", info=info)
    assert label == "West Village, New York, NY" and [a["label"] for a in info["alternatives"]][1] == "West Village, Chicago, IL"
    try:
        PUB.resolve_place("Springfield")
        raise AssertionError("a true toss-up must stay a 400")
    except PUB.BadInput as e:
        assert e.extra.get("error") == "ambiguous_place" and len(e.extra["alternatives"]) == 2
    r = PUB.deals_near(place="West Village", when=local(SD, 17))
    assert [a["label"] for a in r["location"]["place_alternatives"]][:2] == ["West Village, New York, NY", "West Village, Chicago, IL"]
    assert r["hint"].startswith("'West Village' could be more than one place; this is for West Village, New York, NY."), r["hint"]
    # `when` in words: the answer says which moment they were read as; words about the past are refused, not moved
    r = _search(*SD, when="next friday")
    assert re.fullmatch(r"Fri [A-Z][a-z]{2} \d{1,2}, 12:30pm", r["location"]["when_read_as"]), r["location"]
    assert "when_read_as" not in _search(*SD, when=local(SD, 17))["location"]
    now = datetime.now(ZoneInfo("America/Los_Angeles"))
    try:
        # midnight at the start of yesterday is always more than the allowed day back, whatever the hour now
        _search(*SD, when="yesterday 6am" if now.hour >= 7 else "yesterday 12am")
        raise AssertionError("yesterday accepted as today")
    except S.BadRequest as e:
        assert "out of range" in str(e) and "one day back" in str(e)


# ------------------------------------------------------------------ round 6

def _other_day(point, plus=3):
    return [(datetime.now(ZoneInfo(_tz_of(*point))).weekday() + plus) % 7]


def test_round6_no_local_deal_in_the_answer_is_one_machine_field():
    """Round 5: coverage.only_chains was null in 21 answers that were all chains while `say` read "None of the N
    local deals ..." (local deals for another day had matched), so /app showed chain cards with no explanation."""
    b = _area(41.0, -115.2)
    deal(venue(b, 100, 0, "Local Later"), "$5 drafts", start="20:00", end="22:00", days=_other_day(b))        # known, another day
    deal(venue(b, 300, 0, "Burger Chain", brand="burgerchain"), "$5 meal deal all day", scope="brand", brand="burgerchain",
         deal_type="bundle", dayparts=("lunch", "dinner"), cats=("food",),   # (a meal deal, not a chain happy hour)
         start=None, end=None, basis=("bundle_price", "time_limited"))
    con.execute("UPDATE venues SET opening_hours='24/7' WHERE name='Burger Chain'")
    con.commit()
    r = S.search(*b, when=local(b, 17))
    assert [d.get("chain") for d in r["deals"]] == [True], titles(r)
    assert r["coverage"]["only_chains"] is True and r["coverage"]["no_local"] == "none_fit" and r["coverage"]["local_deals"] == 1, r["coverage"]
    assert r["say"].startswith("The one local deal known here is not on right now; chain offers: "), r["say"]
    # a deal at one BRANCH of a chain is a chain row too (flag `chain`), and is not counted as a local deal
    b2 = _area(41.3, -115.2)
    deal(venue(b2, 100, 0, "Chuck E. Cheese", brand="chuck e cheese"), "Topping Tuesday: buy one large pizza, get one 50% off",
         cats=("food",), start="11:00", end="21:00")
    con.commit()
    r = S.search(*b2, when=local(b2, 17))
    assert r["deals"][0]["chain"] is True and r["coverage"]["only_chains"] is True and r["coverage"]["no_local"] == "none_known", r["coverage"]
    assert r["coverage"]["local_deals"] == 0 and r["say"].startswith("No local deals found here yet; chain offers: "), r["say"]
    assert r["worth_mentioning"] is True, "a certain walk-in deal at a branch is still worth a mention"
    # an answer with a local row carries neither field
    r = S.search(*SD, when=local(SD, 17))
    assert "only_chains" not in r["coverage"] and "no_local" not in r["coverage"]


def test_a_chain_is_a_listed_chain_whose_name_the_branch_carries():
    """(2026-11-19, live) Breads Bakery and Bagel Pub carry brand tags of their own and took both chain slots of a
    Midtown "cheap breakfast" answer. A venue is a chain branch only when its chain is on the seed list or the registry
    AND its own name carries every distinctive word of the chain's name (chain_offers.is_branch, the one definition):
    no bare brand tag, no fuzzy key ("Red Rooster Bar and Grill" keyed 'red lobster'), no same-name count."""
    b = _area(41.6, -115.2)
    bakery = venue(b, 100, 0, "Breads Bakery", brand="breads bakery")
    pub = venue(b, 150, 0, "Bagel Pub", brand="bagel pub")
    rooster = venue(b, 200, 0, "Red Rooster Bar and Grill", brand="red lobster")
    vids = [venue(b, 3000 * i, 0, "Bare Burger", website=f"https://www.bareburger.example/loc{i}") for i in range(3)]
    burger = venue(b, 250, 0, "Burger Chain", brand="burgerchain")
    deal(bakery, "$2 bagel with cream cheese", cats=("food",))
    deal(pub, "$3 coffee and a bagel", cats=("food",))
    deal(rooster, "$6 drafts")
    deal(vids[0], "$8 burgers and $5 drafts", cats=("food", "drinks"))
    deal(burger, "$5 drafts at the bar")
    deal(None, "Endless shrimp $25", scope="brand", brand="red lobster", start=None, end=None, cats=("food",))
    con.commit()
    assert S.chain_name_key("Chuck E. Cheese's") == S.chain_name_key("Chuck E. Cheese") and S.chain_name_key("Fogo de Chão") == "fogo de chao"
    r = S.search(*b, when=local(b, 17), limit=25)
    by = {d["venue"]["name"]: d for d in r["deals"] + r.get("chains", [])}
    for name in ("Breads Bakery", "Bagel Pub", "Red Rooster Bar and Grill", "Bare Burger"):
        assert name in by and "chain" not in by[name], (name, by.get(name))
    assert by["Burger Chain"].get("chain") is True, by
    assert not any("shrimp" in d["title"].lower() for d in by.values()), "Red Lobster's offer never reaches Red Rooster"
    assert r["coverage"]["local_deals"] == 4, r["coverage"]


def test_round6_say_stays_inside_its_cap_and_offers_chains_as_options():
    b = _area(42.0, -115.2)
    long_title = ("Free crispy taco, 5-layer burrito, soft taco, cheesy roll-up or cinnamon twists for brand new Rewards members "
                  "who sign up in the app")
    v = venue(b, 2000, 0, "Taco Chain With A Very Long Storefront Name Indeed", brand="tacochain")
    deal(v, long_title, scope="brand", brand="tacochain", start=None, end=None, gates=("new_customer", "app", "loyalty"), trust="reported",
         url="https://tacochain.example/rewards", items=[{"name": "free crispy taco, 5-layer burrito or soft taco of your choice", "price": 0}],
         cats=("food",), tag_items=("tacos",))
    con.execute("UPDATE venues SET opening_hours='24/7' WHERE name LIKE 'Taco Chain%'")
    for i in range(6):
        deal(venue(b, 100 + 40 * i, 0, f"Local Pub {i}"), "$5 drafts", days=_other_day(b))
    con.commit()
    r = S.search(*b, when=local(b, 12, 30), intent="tacos")
    assert len(r["say"]) <= S.SAY_MAX and r["say"].endswith("."), (len(r["say"]), r["say"])
    assert "free free" not in r["say"], r["say"]
    # 8am: a chain breakfast only a third party reports is never a row or the lead; (2026-11-27, after #78) nor is it
    # served under `chains` any more: a chain offer with no source of the chain's own is not served
    # (chain_offers.disagrees). It was "A chain option: ... reported" here before
    b2 = _area(42.3, -115.2)
    v = venue(b2, 150, 0, "McBreakfast", brand="mcbreakfast")
    deal(v, "$4 breakfast meal: sausage muffin, hash browns, small coffee", scope="brand", brand="mcbreakfast", start=None, end="10:30",
         trust="reported", dayparts=("breakfast",), cats=("food", "coffee"), basis=("bundle_price", "time_limited"))
    con.execute("UPDATE venues SET opening_hours='24/7' WHERE name='McBreakfast'")
    deal(venue(b2, 300, 0, "Afternoon Bar"), "$5 drafts, $7 wine", start="15:00", end="18:00")
    con.commit()
    r = S.search(*b2, when=local(b2, 8))
    assert [d["venue"]["name"] for d in r["deals"]] == ["Afternoon Bar"] and not r.get("chains"), r
    assert r["say"].startswith("No breakfast deals on right now near here."), r["say"]
    assert "McBreakfast" not in r["say"] and "A chain option: " not in r["say"] and "Later: " in r["say"], r["say"]
    assert "only_chains" not in r["coverage"]
    # after midnight: a "likely on" row is a guess; what starts next leads, and `say` does not claim "nothing on"
    b3 = _area(42.6, -115.2)
    deal(venue(b3, 100, 0, "Lost Lake", oh="Mo-Su 16:00-02:00"), "$4 wells and drafts late", start="22:00", end=None, dayparts=("late_night",))
    deal(venue(b3, 300, 0, "Day Bar"), "$5 drafts, $7 wine", start="15:00", end="18:00")
    con.commit()
    r = S.search(*b3, when=local(b3, 0, 30))
    assert [d["venue"]["name"] for d in r["deals"]] == ["Day Bar", "Lost Lake"], titles(r)
    assert r["deals"][0]["when"]["text"] == "later today 3-6pm" and r["deals"][1]["when"]["text"].startswith("started at 10pm, end not listed")
    assert r["say"].startswith("Later today: $5 drafts, $7 wine at Day Bar (later today 3-6pm") and \
        "$4 wells and drafts late at Lost Lake (started at 10pm, end not listed" in r["say"], r["say"]
    assert r["worth_mentioning"] is False


def test_round6_venue_names_accents_articles_and_kind_of_place():
    b = _area(43.0, -115.2)
    deal(venue(b, 200, 0, "Fogo de Chão"), "All-day happy hour at the bar: $6 beers, $8 wines")
    w1, w2 = venue(b, 300, 300, "The Whiskey"), venue(b, -600, -300, "The Whiskey")
    deal(w1, "$9 beer and a shot, $8 well drinks")
    deal(w2, "$7 whiskey flights")
    riki = venue(b, 100, -100, "Riki Sushi", cuisine="sushi")
    deal(riki, "Nigori + Sapporo: buy 1 nigori, get 1 Sapporo 50% off", cats=("drinks",), tag_items=("sake", "beer"))
    deal(venue(b, 400, -400, "Chicken Pie Shop"), "Tuesday rib day: two ribs with sides, roll, soup and pie slice for $17.49",
         cats=("food",), start="10:00", end="20:00")
    con.commit()
    r = S.search(*b, when=local(b, 17), intent="Fogo de Chao")
    assert r["match"]["venue"] == "Fogo de Chão" and r["deals"][0]["rank_tier"] == R.TIER_FOCUS, r.get("match")
    assert S.search(*b, when=local(b, 17), intent="fogo de chão happy hour")["match"]["venue"] == "Fogo de Chão"
    # "The Whiskey": a venue's whole name, article included, even though the word is ask vocabulary; both are listed
    r = S.search(*b, when=local(b, 17), intent="The Whiskey")
    assert r["match"]["venue"] == "The Whiskey" and r["match"]["deals"] == 2 and len(r["match"]["venues"]) == 2, r["match"]
    assert [d["venue"]["name"] for d in r["deals"][:2]] == ["The Whiskey"] * 2 and {d["rank_tier"] for d in r["deals"][:2]} == {R.TIER_FOCUS}
    assert "match" not in S.search(*b, when=local(b, 17), intent="whiskey"), "the bare word is still an ask, not the bar"
    # a place named for the asked thing whose deal is about something else: an honest empty list and one labelled line
    # (2026-11-20) among the alternatives, never as a row of the answer (`also` counted as one: s8 blind test)
    r = S.search(*b, when=local(b, 17), intent="sushi")
    alt = [a for a in r.get("alternatives") or [] if a["alt"] == "near_miss"]
    assert r["deals"] == [] and not r.get("also") and alt and alt[0]["venue"]["name"] == "Riki Sushi", (titles(r), r.get("alternatives"))
    assert alt[0]["label"] == "a sushi place; this deal is not on sushi" and "Riki Sushi" in r["say"] and r["say"].startswith("No sushi deals"), r["say"]
    # "pie slice" is not pizza
    r = S.search(*b, when=local(b, 17), intent="pizza")
    assert "Chicken Pie Shop" not in [d["venue"]["name"] for d in r["deals"]], titles(r)


def test_round6_site_hours_cut_a_window_and_map_hours_only_hedge_it():
    b = _area(43.4, -115.2)
    otb = venue(b, 100, 0, "OTB", oh="Mo-Su 17:00-02:00")
    deal(otb, "$9 half-dozen oysters, $10 spritz", cats=("food", "drinks"), start="16:00", end="18:00")
    u31 = venue(b, 300, 0, "U31", oh="Mo-Su 17:00-02:00")
    deal(u31, "$4 wells and $5 drafts all day", start=None, end=None)
    con.commit()
    S._SITE_HOURS["at"] = 0
    r = S.search(*b, when=local(b, 16, 30), intent="OTB")
    w = r["deals"][0]["when"]
    assert w["text"] == "4-6pm; the listed opening hours differ" and w["hedged"] and w["status"] == "on_now", w
    assert S.search(*b, when=local(b, 12), intent="OTB")["deals"][0]["when"]["text"] == "today 4-6pm"
    con.execute("INSERT OR REPLACE INTO meta (k, v) VALUES (?, ?)", (f"hours:{otb}", json.dumps({"src": "site", "url": "https://otb.example"})))
    con.commit()
    S._SITE_HOURS["at"] = 0
    r = S.search(*b, when=local(b, 16, 30), intent="OTB")
    assert r["deals"][0]["when"]["text"] == "starts at 5pm, until 6pm" and "hedged" not in r["deals"][0]["when"], r["deals"][0]["when"]
    # the opening time is said, also when the ask is about another moment than the reader's clock
    r = S.search(*b, when=local(b, 12, 15), intent="U31")
    assert r["deals"][0]["when"]["text"] == "today from 5pm (when it opens)" and r["deals"][0]["when"]["schedule"] is not None if "schedule" in r["deals"][0]["when"] else True
    r = _search(*b, when=local(b, 12, 15), intent="U31", _now=local(b, 9))
    assert r["deals"][0]["when"]["text"] == "today from 5pm (when it opens)", r["deals"][0]["when"]


def test_round6_the_graph_read_is_cached_only_when_switched_on():
    b = _area(43.8, -115.2)
    deal(venue(b, 100, 0, "Cache Bar"), "$5 drafts")
    con.commit()
    assert S.GRAPH_TTL_S == 0, "off by default: a write is visible to the next search"
    calls = []
    real = S._read_graph
    S._read_graph = lambda *a, **k: (calls.append(1), real(*a, **k))[1]
    try:
        S.GRAPH_TTL_S = 30.0
        a1 = S.search(*b, when=local(b, 17))
        n1 = len(calls)                                # the circle, and the one "farther" look of a thin answer
        a2 = S.search(*b, when=local(b, 17))
        assert n1 >= 1 and len(calls) == n1 and titles(a1) == titles(a2) == ["$5 drafts"], calls
        # (review of #28) a read the request itself made stale (the map loaded while it waited) skips the cache and
        # refreshes it: the first answer in a new place had shown no venue, the read before the map being < 3 s old
        n2 = len(calls)
        v1, _ = S.read_graph(*b, 1600, country="US")
        v2, _ = S.read_graph(*b, 1600, country="US", fresh=True)
        v3, _ = S.read_graph(*b, 1600, country="US")
        assert len(calls) == n2 + 2 and v3 is v2 and v1 is not v2, calls
        S.GRAPH_TTL_S = 0
        S.search(*b, when=local(b, 17))
        assert len(calls) > n2 + 2
        # (code audit 2026-11-19) bounded: never more than _GRAPH_MAX circles, and expired ones go on the next insert
        # (they stayed until 256 piled up: 2.3 GB in a 300-ask test)
        import time
        S.GRAPH_TTL_S = 0.3
        for i in range(S._GRAPH_MAX + 8):
            S.read_graph(b[0] + i * 1e-4, b[1], 1600, country="US")
        assert len(S._GRAPH) == S._GRAPH_MAX, len(S._GRAPH)
        time.sleep(0.35)
        S.read_graph(*b, 1600, country="US")
        assert len(S._GRAPH) == 1, len(S._GRAPH)
    finally:
        S._read_graph, S.GRAPH_TTL_S = real, 0
        S._GRAPH.clear()
    # meta prefixes are read as a key range (LIKE 'p%' scanned the table): exactly the keys that start with it
    mine = {"hours:a~", "hours:~", "hours;~", "hoursx~", "hour~", "closed_days:v~", "closedxdays:v~", "Closed:v~", "closed:v~"}
    con.executemany("INSERT OR REPLACE INTO meta VALUES (?, '1')", [(k,) for k in mine])
    got = lambda p: sorted({r[0] for r in S.store.meta_prefix(con, p, "k")} & mine)  # noqa: E731
    assert got("hours:") == ["hours:a~", "hours:~"] and got("closed_days:") == ["closed_days:v~"], got("hours:")
    assert got("closed:") == ["closed:v~"], got("closed:")
    con.executemany("DELETE FROM meta WHERE k=?", [(k,) for k in mine])
    con.commit()



def test_round7_find_mode_fills_to_15_in_groups_and_reads_channel_words():
    """Item / meal / channel asks are find mode: default limit 15, rows labelled by group, chains as ordinary rows;
    "delivery deal", "BOGO", "bubble tea" are filters, never a venue's name (round 7: "No venue called 'BOGO'")."""
    base = _area(36.2, -115.25)
    for k in range(18):
        deal(venue(base, 80 * k, 30, f"Spot {k}", cuisine="mexican"), f"${6 + k % 5} burrito " + ["special", "plate", "combo", "lunch", "deal", "box"][k % 6],
             dayparts=("lunch",), cats=("food",), start="11:00", end="15:00", deal_type="price_point")
    deal(venue(base, 90, -60, "ViVi Bubble Tea", cuisine="bubble_tea"), "$1 off any milk tea", dayparts=("lunch",),
         cats=("coffee",), start="10:00", end="20:00", deal_type="amount_off")
    deal(venue(base, 120, -90, "Delivery Kitchen"), "$5 off delivery orders over $25", dayparts=("lunch", "dinner"),
         cats=("food",), start="11:00", end="22:00", channel="delivery", deal_type="amount_off")
    con.commit()
    r = S.search(*base, when=local(base, 12, 30), intent="burritos near me")
    assert r["mode"] == "find" and len(r["deals"]) == 15 and r["next"]["limit"] == 15, (len(r["deals"]), r.get("mode"))
    assert {d["group"] for d in r["deals"]} == {"match_now"} and all(d["label"] == "on now" for d in r["deals"])
    assert r["groups"] == [{"group": "match_now", "label": "Burrito deals", "n": 15, "total": 18}], r["groups"]
    assert r["say"].startswith("Burrito deals on now: ") and "Also: 12 more on now." in r["say"], r["say"]
    assert len(S.search(*base, when=local(base, 12, 30), intent="burritos near me", limit=5)["deals"]) == 5
    r = S.search(*base, when=local(base, 12, 30))
    assert "mode" not in r and len(r["deals"]) <= 10, "no words: the best deal right now, 10 rows"
    r = S.search(*base, when=local(base, 12, 30), intent="bubble tea")
    assert "match" not in r and titles(r) == ["$1 off any milk tea"], (r.get("match"), titles(r))
    for q in ("delivery deal", "pickup deal", "BOGO", "free"):
        r = S.search(*base, when=local(base, 12, 30), intent=q)
        assert "match" not in r and "No venue called" not in r["say"], (q, r["say"])
    r = S.search(*base, when=local(base, 12, 30), intent="delivery deal")
    assert r["deals"][0]["title"] == "$5 off delivery orders over $25" and r["deals"][0]["group"] == "match_now", titles(r)

def test_round8_near_circle_farther_group_and_places():
    """Round 8: in a dense area every row within 1.2 km comes before any beyond it (a trailing `farther` group, only
    to reach 15); a thin item ask gets `places` (open places of that kind with no deal known: never deals)."""
    base = _area(36.6, -115.65)
    deal(venue(base, 300, 0, "Taqueria Cerca", cuisine="mexican", oh="Mo-Su 10:00-22:00"), "$7 burrito lunch special",
         dayparts=("lunch",), cats=("food",), start="11:00", end="15:00", deal_type="price_point")
    deal(venue(base, 1700, 0, "Taqueria Lejos", cuisine="mexican", oh="Mo-Su 10:00-22:00"), "$5 burrito lunch special",
         dayparts=("lunch",), cats=("food",), start="11:00", end="15:00", deal_type="price_point")
    venue(base, 150, 100, "El Burrito Loco", cuisine="mexican", oh="Mo-Su 10:00-22:00")       # open, no deal
    venue(base, 200, 100, "Burrito Night Owl", cuisine="mexican", oh="Mo-Su 20:00-23:00")     # closed at 12:30
    deal(venue(base, 250, 100, "Cantina Bar", cuisine="mexican", oh="Mo-Su 10:00-23:00"), "$5 margaritas",
         start="16:00", end="19:00")                                                         # has a deal: not a place
    con.commit()
    old = R.FIND_DENSE_VENUES
    R.FIND_DENSE_VENUES = 3                    # a synthetic map is small; NYC points hold 600+ venues within 1.2 km
    try:
        r = S.search(*base, when=local(base, 12, 30), intent="burritos near me")
    finally:
        R.FIND_DENSE_VENUES = old
    got = [(d["venue"]["name"], d["group"]) for d in r["deals"]]
    assert got == [("Taqueria Cerca", "match_now"), ("Taqueria Lejos", "farther")], got
    assert r["location"]["near_m"] == 1200 and r["location"]["radius_m"] == 2500, r["location"]
    assert r["deals"][1]["label"].startswith("farther, 1.7 km; on"), r["deals"][1]["label"]
    assert {"group": "farther", "label": "Farther than 1.2 km", "n": 1, "total": 1} in r["groups"], r["groups"]
    names = [p["name"] for p in r.get("places") or []]
    assert names and names[0] == "El Burrito Loco" and "Burrito Night Owl" not in names and "Cantina Bar" not in names, r.get("places")
    assert all(p["note"] == "no deal known" and p["open"] in ("open", "likely open") for p in r["places"])
    assert not set(names) & {d["venue"]["name"] for d in r["deals"]}, "places are never deals"
    assert r["say"].startswith("Only 1 burrito deal known within 1.2 km; on now: "), r["say"]
    assert "place nearby without a known deal" in r["say"] or "places nearby without a known deal" in r["say"], r["say"]
    # no words / happy hour: best mode, untouched (no near_m, no places)
    r = S.search(*base, when=local(base, 17, 30), intent="happy hour")
    assert "places" not in r and "near_m" not in r["location"] and "mode" not in r


def test_round9_menu_prices_places_closed_and_name_price():
    """Round 9: a menu price (basis menu_price) is its own group, worded "menu prices", never a deal, and never in a
    best-mode answer; `places` drops permanently closed venues (meta closed:<id> or venues.status), a place whose
    name states another kind ("International Burgers" for tacos), and lists a name's price first."""
    base = _area(37.1, -116.15)
    oh = "Mo-Su 10:00-23:00"
    deal(venue(base, 200, 0, "Taqueria Real", cuisine="mexican", oh=oh), "$9 burrito lunch special", dayparts=("lunch",),
         cats=("food",), start="11:00", end="15:00", deal_type="price_point")
    deal(venue(base, 300, 0, "Casa Burrito", cuisine="mexican", oh=oh), "$13 Carne asada burrito", dayparts=("lunch", "dinner"),
         cats=("food",), start=None, end=None, deal_type="price_point", basis=("menu_price", "days_unstated", "hours_unstated"),
         tag_items=("burrito",), items=[{"name": "carne asada burrito", "price": 13}], price=13,
         summary="Carne asada burrito: $13 on the menu.")
    venue(base, 150, 50, "International Burgers", cuisine="burger;mexican", oh=oh)
    shut = venue(base, 160, 50, "Burrito Gone", cuisine="mexican", oh=oh)
    venue(base, 400, 50, "$5 Burrito Spot", cuisine="mexican", oh=oh)
    venue(base, 170, 50, "El Burrito Abierto", cuisine="mexican", oh=oh)
    con.execute("INSERT OR REPLACE INTO meta (k, v) VALUES (?, ?)", (f"closed:{shut}", "1"))
    con.commit()
    S._CLOSED_VENUES["at"] = 0
    old = R.FIND_DENSE_VENUES
    R.FIND_DENSE_VENUES = 3
    try:
        r = S.search(*base, when=local(base, 12, 30), intent="burritos near me")
        best = S.search(*base, when=local(base, 12, 30))
    finally:
        R.FIND_DENSE_VENUES = old
    # (2026-12-07, owner decision 2) the menu price is listed apart, after the deals, never among them
    got = [(d["venue"]["name"], d["group"], d["label"]) for d in r["deals"]]
    assert got == [("Taqueria Real", "match_now", "on now")], got
    mp = r.get("menu_prices") or []
    assert [(d["venue"]["name"], d["label"], d["menu_price"], d["deal_class"]) for d in mp] == \
        [("Casa Burrito", "menu price: what it costs here, not a deal", True, "menu_price")], mp
    assert "group" not in mp[0] and all(g["group"] != "menu_price" for g in r["groups"]), r["groups"]
    assert "Menu prices, not deals: $13 Carne asada burrito at Casa Burrito" in r["say"], r["say"]
    assert mp[0]["id"][:8] not in (r.get("next") or {}).get("exclude", []), "a menu price is in no page"
    assert not any("Carne" in d["title"] for d in best["deals"]) and not best.get("menu_prices"), best
    os.environ["ATLAS_MENU_SPLIT"] = "0"       # the switch: served among the deals, as the 2026-12-04 group
    try:
        R.FIND_DENSE_VENUES = 3
        r = S.search(*base, when=local(base, 12, 30), intent="burritos near me")
    finally:
        R.FIND_DENSE_VENUES = old
        os.environ.pop("ATLAS_MENU_SPLIT")
    got = [(d["venue"]["name"], d["group"], d["label"]) for d in r["deals"]]
    assert got == [("Taqueria Real", "match_now", "on now"), ("Casa Burrito", "menu_price", "menu price: $13 burrito")], got
    # (2026-12-04, board #72) a menu price says so as data; an offer never does
    assert [d.get("menu_price") for d in r["deals"]] == [None, True], r["deals"]
    assert {"group": "menu_price", "label": "Menu prices (what it costs, not deals)", "n": 1, "total": 1} in r["groups"]
    assert not r.get("menu_prices")
    assert "Plus 1 nearby place with menu prices." in r["say"] and "2 burrito deals" not in r["say"], r["say"]
    names = [p["name"] for p in r.get("places") or []]
    assert names[0] == "$5 Burrito Spot" and r["places"][0]["name_price"] == "$5", r.get("places")
    assert "El Burrito Abierto" in names and "Burrito Gone" not in names and "International Burgers" not in names, names
    assert "Casa Burrito" not in names, "a place with a menu price is not a place with nothing known"
    assert "Carne asada" not in json.dumps(best), "a menu price is never in a best-mode answer"



def test_round10_name_price_slices_caveats_whole_pies_and_closed_places():
    """Round 10: a pizza place whose name states a slice price is a served everyday row for "slice", sourced to the
    name (trust reported, label and trust_label say so); `caveats` (shared_menu) with fields=full; the trailing count
    says whole-pie deals and whole-pie prices apart; `places` honours a closure recorded as JSON with its source."""
    base = _area(37.3, -116.35)
    oh = "Mo-Su 10:00-23:00"
    venue(base, 120, 0, "$1.50 Fresh Pizza", cuisine="pizza", oh=oh)
    venue(base, 140, 0, "99¢ Pizza", cuisine="pizza", oh=oh)
    venue(base, 160, 0, "$5 Pizza Palace", cuisine="pizza", oh=oh)              # over the slice ceiling: not a row
    menu = venue(base, 180, 0, "Shared Slices", cuisine="pizza", oh=oh)
    deal(menu, "$3 Cheese slice", dayparts=("lunch", "dinner"), cats=("food",), start=None, end=None, deal_type="price_point",
         basis=("everyday_value",), tag_items=("pizza", "slice"), items=[{"name": "cheese slice", "price": 3}], price=3)
    did = con.execute("SELECT deal_id FROM deals WHERE venue_id=?", (menu,)).fetchone()[0]
    con.execute("INSERT OR IGNORE INTO tags VALUES (?,?,?)", (did, "caveat", "shared_menu"))
    pies = venue(base, 200, 0, "Pie Bar", cuisine="pizza", oh=oh)
    deal(pies, "$12 large cheese pie, every day", dayparts=("lunch", "dinner"), cats=("food",), start=None, end=None,
         deal_type="price_point", basis=("everyday_value",), tag_items=("pizza",), items=[{"name": "large cheese pie", "price": 12}])
    pies2 = venue(base, 220, 0, "Pie Night", cuisine="pizza", oh=oh)
    deal(pies2, "Half off whole pies 11am-11pm", dayparts=("lunch", "dinner"), cats=("food",), start="11:00", end="23:00",
         deal_type="percent_off", basis=("percent_off", "time_limited"), tag_items=("pizza",))
    gone = venue(base, 130, 0, "Closed Pizza Co", cuisine="pizza", oh=oh)
    con.execute("INSERT OR REPLACE INTO meta (k, v) VALUES (?, ?)", (f"closed:{gone}", json.dumps(
        {"permanent": True, "src": "news", "url": "https://news.example/closed", "source_date": "2024-12-27"})))
    con.commit()
    S._CLOSED_VENUES["at"] = 0
    old = R.FIND_DENSE_VENUES
    R.FIND_DENSE_VENUES = 3
    try:
        r = S.search(*base, when=local(base, 12, 30), intent="slice of pizza", fields="full")
    finally:
        R.FIND_DENSE_VENUES = old
    rows = {d["venue"]["name"]: d for d in r["deals"]}
    assert "$1.50 Fresh Pizza" in rows and "99¢ Pizza" in rows and "$5 Pizza Palace" not in rows, list(rows)
    nm = rows["$1.50 Fresh Pizza"]
    assert nm["group"] == "everyday" and nm["label"] == "everyday price: $1.50 slice; price from the shop's name", nm["label"]
    assert nm["trust"] == "reported" and "shop's name" in nm["trust_label"] and nm.get("price_source") == "venue_name"
    assert rows["99¢ Pizza"]["label"].startswith("everyday price: $0.99 slice")
    assert rows["Shared Slices"].get("caveats") == ["shared_menu"], rows["Shared Slices"]
    assert "Closed Pizza Co" not in rows and "Closed Pizza Co" not in [p["name"] for p in r.get("places") or []]
    labs = {d["venue"]["name"]: d["label"] for d in r["deals"] if d["group"] == "whole_pie"}
    # (2026-12-07, owner decision 2) a plain $12 whole-pie price is a menu price: listed apart, not counted as a deal
    assert "Pie Bar" not in labs and labs.get("Pie Night") == "whole pie; on now", labs
    assert [d["venue"]["name"] for d in r.get("menu_prices") or []] == ["Pie Bar"], r.get("menu_prices")
    assert "whole-pie price" not in r["say"] and "2 whole-pie deals" not in r["say"], r["say"]
    lean = S.search(*base, when=local(base, 12, 30), intent="slice of pizza")
    assert all("caveats" not in d for d in lean["deals"]), "caveats only with fields=full"
    assert S.name_price("99 Cent Fresh Pizza") == 0.99 and S.name_price("Joe's Pizza") is None


# ---------------------------------------------------------------- round 12: how the words of an ask are read
# The edge battery of 2026-11-17 (~690 asks from Union Square). Clock pinned by `when`; the geocoder is the stub, fed
# answers recorded from Nominatim that day; the gazetteer (dealfinder.geo) places Times Square and Bryant Park.
USQ = (40.7359, -73.9911)
TS = (40.7580, -73.9855)                 # Times Square (gazetteer)
BP = (40.7536, -73.9832)                 # Bryant Park (gazetteer)
TUE_NOON, TUE_6PM = "2026-11-17T12:30:00", "2026-11-17T18:05:00"
THANKSGIVING, MONDAY_BEFORE = "2026-11-26T17:30:00", "2026-11-23T17:30:00"
R12 = {}


def _r12_graph():
    if R12:
        return R12
    food = dict(cats=("food",), dayparts=("lunch", "dinner"))
    venue(USQ, 250, 0, "The Times Eatery", amenity="restaurant")
    venue(USQ, 350, 100, "Bryant Park Grill", amenity="restaurant")
    venue(USQ, 300, -150, "Dim Sum Bloom", amenity="restaurant", cuisine="chinese")
    R12["ts_pizza"] = deal(venue(TS, 120, 0, "Midtown Slice", amenity="restaurant", cuisine="pizza"), "$3 cheese slice",
                           start="11:00", end="21:00", tag_items=("pizza",), deal_type="price_point", basis=("special_price",), **food)
    R12["bp_lunch"] = deal(venue(BP, 100, 50, "Park Lunch Co", amenity="restaurant"), "$14 lunch plate", dayparts=("lunch",),
                           cats=("food",), start="11:00", end="15:00", deal_type="special", basis=("lunch_special",))
    R12["pizza"] = deal(venue(USQ, 150, 0, "Sal's", amenity="restaurant", cuisine="pizza"), "$4 pizza slice and soda",
                        start="11:00", end="21:00", tag_items=("pizza",), deal_type="price_point", basis=("special_price",), **food)
    R12["sushi"] = deal(venue(USQ, 200, 120, "Roll Call", amenity="restaurant", cuisine="sushi"), "$5 sushi hand rolls",
                        start="11:00", end="21:00", tag_items=("sushi",), deal_type="price_point", basis=("special_price",), **food)
    R12["burger"] = deal(venue(USQ, 260, -60, "Burger Joint", amenity="restaurant", cuisine="burger"), "$9 burger and fries",
                         start="11:00", end="22:00", tag_items=("burger",), deal_type="price_point", basis=("special_price",), **food)
    R12["bar"] = deal(venue(USQ, 120, -120, "Corner Bar"), "$5 wells and $4 pints", dayparts=("happy_hour",), start="11:00",
                      end="22:00", tag_items=("beer",))
    R12["tecate"] = deal(venue(USQ, 90, 60, "Tap Room"), "Happy hour: $6 Tecate, $9 margarita picante, $9 pinot grigio",
                         start="11:00", end="22:00", tag_items=("beer", "margarita"), cuisine=("mexican", "italian"))
    R12["enchilada"] = deal(venue(USQ, 600, 0, "Casa Mexico", amenity="restaurant", cuisine="mexican"), "$12 enchilada lunch",
                            dayparts=("lunch",), cats=("food",), start="11:00", end="15:00", cuisine=("mexican",),
                            deal_type="special", basis=("lunch_special",))
    R12["pints"] = deal(venue(USQ, 60, 0, "Pint House"), "$5 pints", start="11:00", end="23:00", tag_items=("beer",))
    R12["pie_pint"] = deal(venue(USQ, 700, 0, "Pie & Pint", amenity="restaurant"), "$8 pizza and a $5 beer", cats=("food", "drinks"),
                           dayparts=("lunch", "dinner"), start="11:00", end="22:00", tag_items=("pizza", "beer"))
    R12["mcd"] = deal(venue(USQ, 100, 30, "McDonald's", brand="mcdonalds", amenity="fast_food"), "$8 quarter pounder meal",
                      dayparts=("dinner",), cats=("food",), start="17:00", end="22:00", tag_items=("burger",), deal_type="price_point")
    R12["bistro"] = deal(venue(USQ, 900, 0, "Bistro Rouge", amenity="restaurant", cuisine="french"), "Prix fixe dinner $35",
                         dayparts=("dinner",), cats=("food",), start="17:00", end="22:00", deal_type="special")
    R12["weekday"] = deal(venue(USQ, 400, 300, "Weekday Tavern"), "Mon-Fri 4-7pm: $6 drafts", days=[0, 1, 2, 3, 4], tag_items=("beer",))
    R12["holiday_txt"] = deal(venue(USQ, 450, 300, "Daily Tap"), "Daily 4-7pm: $5 wells (not valid on holidays)", tag_items=("cocktail",))
    R12["brunch"] = deal(venue(USQ, 500, -300, "Brunch House", amenity="restaurant"), "$25 bottomless mimosas with brunch",
                         dayparts=("brunch",), cats=("food", "drinks"), days=[5, 6], start="11:00", end="15:00",
                         tag_items=("mimosa",))
    con.execute("INSERT OR REPLACE INTO brands (brand_key, name, n_venues) VALUES ('mcdonalds', 'McDonald''s', 40)")
    con.commit()
    return R12


def _names(r, keys=("deals",)):
    return [d["venue"]["name"] for k in keys for d in r.get(k) or []]


def test_round12_a_place_in_the_words_moves_the_search_before_any_venue_name():
    """1. "pizza near Times Square" answered "No deals known for The Times Eatery" at Union Square; "lunch near Bryant
    Park" matched "Bryant Park Grill". A place after near / in / around is read before a venue name inside it."""
    _r12_graph()
    r = S.search(*USQ, when=TUE_NOON, intent="pizza near Times Square")
    assert r["location"].get("moved_from") and "Times Square" in r["location"]["label"], r["location"]
    assert "Midtown Slice" in _names(r) and "Times Eatery" not in r["say"] and not r.get("match"), r["say"]
    assert r["understood"]["facets"]["item"] == ["pizza"] and r["understood"]["place"] == "Times Square"
    r = S.search(*USQ, when=TUE_NOON, intent="lunch near Bryant Park")
    assert r["location"].get("moved_from") and "Park Lunch Co" in _names(r) and "Bryant Park Grill" not in r["say"], r["say"]
    # a nearby venue whose whole name is the words is still that venue
    r = S.search(*USQ, when=TUE_NOON, intent="deals at Sal's")
    assert r.get("match", {}).get("venue") == "Sal's"


def test_round12_place_eq_one_policy_market_first_and_honest_failures():
    """2. place=: "Chelsea" (no position) was a 400 or London; the geocoder that did not answer said "could not find
    that place". One policy (search.choose_place) for place= and a place in q: near the caller, else the target
    market, else a far more prominent reading; the answer says which and lists the others."""
    from dealfinder import public as PUB
    chelsea = {"ambiguous": True, "lat": 51.4889, "lon": -0.1654, "label": "Chelsea, London, UK", "alternatives": [
        {"label": "Chelsea, London, UK", "lat": 51.4889, "lon": -0.1654, "importance": 0.589},
        {"label": "Chelsea District, New York, NY", "lat": 40.7465, "lon": -74.0015, "importance": 0.523},
        {"label": "Chelsea, MA", "lat": 42.3912, "lon": -71.0369, "importance": 0.509}]}

    class GeocodeUnavailable(Exception):
        pass

    def stub(text, near=None):
        if text == "Chelsea":
            return chelsea
        raise GeocodeUnavailable(text)
    old = venues_stub.geocode_place
    venues_stub.geocode_place = stub
    try:
        info = {}
        lat, lon, label = PUB.resolve_place("Chelsea", info=info)
        assert label == "Chelsea District, New York, NY" and round(lat, 2) == 40.75, label
        assert [a["label"] for a in info["alternatives"]][0] == "Chelsea, London, UK"
        try:
            PUB.resolve_place("Staten Island Ferry Terminal Zzz")
            raise AssertionError("a geocoder that does not answer must say so")
        except PUB.BadInput as e:
            assert e.extra.get("error") == "place_lookup_unavailable" and "could not find" not in str(e), e
    finally:
        venues_stub.geocode_place = old


def test_round12_negations_exclude_what_they_name():
    """3. "not pizza" returned pizza, "anything but sushi" sushi, "no bars" bar happy hours."""
    _r12_graph()
    r = S.search(*USQ, when=TUE_NOON, intent="not pizza", limit=25)
    assert "Sal's" not in _names(r, ("deals", "also")) and "Burger Joint" in _names(r), _names(r)
    assert r["understood"]["negations"] == {"item": ["pizza"]} and "Leaving out pizza" in r["hint"]
    r = S.search(*USQ, when=TUE_NOON, intent="anything but sushi", limit=25)
    assert "Roll Call" not in _names(r, ("deals", "also")) and "Sal's" in _names(r), _names(r)
    r = S.search(*USQ, when=TUE_NOON, intent="no bars", limit=25)
    assert not {"Corner Bar", "Pint House", "Tap Room"} & set(_names(r, ("deals", "also"))), _names(r)
    # "no more than $10" is a price, not a negation
    assert I.parse("no more than $10 tacos", NOW)["exclude"] == {} and I.parse("no more than $10 tacos", NOW)["max_price"] == 10


def test_round12_labels_and_leads_fit_the_ask():
    """4. "lunch special" at 6:05pm led "Lunch deals on then: McDonald's"; "mexican" led with a bar's happy hour (a
    Tecate tagged mexican); "pizza and beer" showed no pizza; "date night" led with McDonald's."""
    _r12_graph()
    r = S.search(*USQ, when=TUE_6PM, intent="lunch special")
    assert r["say"].startswith("Lunch hours (11am-3pm) are over"), r["say"]
    r = S.search(*USQ, when=TUE_NOON, intent="mexican")
    assert "Tap Room" not in _names(r) and _names(r)[0] == "Casa Mexico", _names(r)
    r = S.search(*USQ, when=TUE_NOON, intent="pizza and beer")
    assert _names(r)[0] == "Pie & Pint" and r["say"].startswith("Pizza deals on now: $8 pizza"), r["say"]
    r = S.search(*USQ, when="2026-11-17T18:30:00", intent="date night")
    names = _names(r)       # the counter (a chain, 100 m away) follows every sit-down place, the farthest included
    assert names[-1] == "McDonald's" and "Bistro Rouge" in names and r["understood"]["facets"]["style"] == ["sit_down"], names


@real_holidays
def test_round12_holidays_hedge_weekday_deals():
    """5. On Thanksgiving weekday deals were "on then" though venues say "except holidays"."""
    _r12_graph()
    # (2026-12-25) a weekday deal keeps its standing and says the doubt; one that leaves holidays out is unconfirmed
    for v, st in (("Weekday Tavern", ("on_now", "on_then")), ("Daily Tap", ("unconfirmed",))):
        r = S.search(*USQ, when=THANKSGIVING, intent=v)
        w = r["deals"][0]["when"]
        assert w["status"] in st and w["hedged"] and w["holiday"] == "Thanksgiving" and "may not run on Thanksgiving" in w["text"], w
    r = S.search(*USQ, when=THANKSGIVING, intent="happy hour")
    assert "Thanksgiving: opening hours and deals may differ" in r["say"], r["say"]
    assert r["location"]["holiday"] == "Thanksgiving"
    # (2026-11-19, seed-5 truth check) every answer on the holiday says so, weekday deal in the circle or not
    r = S.search(*USQ, when=THANKSGIVING, intent="sushi")
    assert "Thanksgiving: opening hours and deals may differ" in r["say"], r["say"]
    r = S.search(*USQ, when=MONDAY_BEFORE, intent="Weekday Tavern")
    assert r["deals"][0]["when"]["status"] == "on_now" and "holiday" not in r["deals"][0]["when"]
    assert "holiday" not in r["location"] and "Thanksgiving" not in r["say"]
    from dealfinder.atlas import ontology as O
    from datetime import date
    assert O.holiday_on(date(2026, 11, 26)) == "Thanksgiving" and O.holiday_on(date(2026, 12, 31)) == "New Year's Eve"
    assert O.holiday_on(date(2027, 7, 5)) == "Independence Day (observed)" and O.holiday_on(date(2026, 11, 24)) is None


def test_round12_time_words_are_read_tolerantly():
    """6. when="christmas eve 7pm" and "mañana a las 6pm" were read as today; "18:00" and "midnight" were 400s;
    "nye" in q was ignored silently."""
    tz = ZoneInfo("America/New_York")
    now = datetime(2026, 11, 17, 12, 30, tzinfo=tz)
    assert I.when_words("christmas eve 7pm", now) == datetime(2026, 12, 24, 19, 0, tzinfo=tz)
    try:
        S.parse_when("christmas eve 7pm", tz, now)
        raise AssertionError("Dec 24 is beyond the 14 days deals are known for: said, never read as today")
    except S.BadRequest as e:
        assert "2026-12-24T19:00" in str(e)
    assert S.parse_when("mañana a las 6pm", tz, now) == datetime(2026, 11, 18, 18, 0, tzinfo=tz)
    assert S.parse_when("18:00", tz, now) == datetime(2026, 11, 17, 18, 0, tzinfo=tz)
    assert S.parse_when("midnight", tz, now) == datetime(2026, 11, 18, 0, 0, tzinfo=tz)
    assert I.parse("dec 24 7pm", now)["when"] == datetime(2026, 12, 24, 19, 0, tzinfo=tz)
    _r12_graph()
    r = S.search(*USQ, when=TUE_NOON, intent="nye drinks")
    assert "Read 'nye' as 'new year's eve'" in r["hint"] and "Thu Dec 31, more than 14 days away" in r["hint"], r["hint"]
    r = S.search(*USQ, when=TUE_NOON, intent="after work drinks")
    assert r["understood"]["facets"]["daypart"] == ["happy_hour"], r["understood"]


def test_round12_misspellings_slang_spanish_and_diets_are_vocabulary():
    """7. "pizzza", "cofee", "chopped cheese", "gluten free", "hora feliz" got "No venue called 'X'"; "dim sum" and
    "kosher" matched venue names. The ontology (rewrites, fuzzy match on the facets) is read before any venue name."""
    want = {"pizzza": ("items", ["pizza"]), "cofee": ("items", ["coffee"]), "chopped cheese": ("items", ["sandwich"]),
            "gluten free": ("cuisines", ["gluten free"]), "hora feliz": ("dayparts", ["happy_hour"]),
            "dim sum": ("cuisines", ["dim sum"]), "kosher": ("cuisines", ["kosher"]), "cerveza barata": ("items", ["beer"])}
    for q, (k, v) in want.items():
        p = I.parse(q, NOW)
        assert p[k] == v and not p["leftover"], (q, p[k], p["leftover"])
    assert I.parse("pizzza", NOW)["read_as"] == [("pizzza", "pizza")] and I.parse("cerveza barata", NOW)["cheap"]
    assert I.parse("Joe's Pizza", NOW)["leftover"] == "Joe's" and not I.parse("past midnight", NOW)["read_as"]
    _r12_graph()
    for q in ("pizzza", "dim sum", "kosher", "hora feliz"):
        r = S.search(*USQ, when=TUE_NOON, intent=q)
        assert not r.get("match") and "No venue called" not in r["say"] and "Dim Sum Bloom" not in r["say"], (q, r["say"])
    r = S.search(*USQ, when=TUE_NOON, intent="pizzza")
    assert _names(r)[0] == "Sal's" and r["understood"]["read_as"] == [{"said": "pizzza", "as": "pizza"}]


def test_round12_deals_on_other_days_are_never_none_known():
    """8. "bottomless brunch" on a Tuesday said "No brunch deals known" though a Saturday brunch deal is nearby."""
    _r12_graph()
    r = S.search(*USQ, when=TUE_NOON, intent="bottomless brunch")
    assert "known" not in r["say"] and "$25 bottomless mimosas with brunch at Brunch House (Sat" in r["say"], r["say"]
    # (2026-11-19, seed-5 truth check) a find ask: another day's row never leads `deals`; it is a labelled alternative
    assert not any(d["when"]["status"] == "other_day" for d in r["deals"]), r["deals"]
    alt = [a for a in r["alternatives"] if a["alt"] == "next_on"]
    assert alt and alt[0]["label"].startswith("not on now: brunch, next Sat"), r["alternatives"]
    # with everyday prices first (the battery's case), the lead still names the other day
    say = S._say_find([{"id": "e1", "group": "everyday", "title": "$1.25 Plain bagel", "venue": {"name": "Bagel Co", "distance_m": 300},
                        "when": {"text": "on now", "status": "on_now"}, "label": "everyday price: $1.25"},
                       {"id": "o1", "group": "another_day", "title": "$25 bottomless mimosas", "venue": {"name": "Brunch House",
                        "distance_m": 500}, "when": {"text": "Sat 11am-3pm", "status": "other_day"}, "label": "another day"}],
                      [], {}, {"status": "fresh"}, "Union Square", I.parse("bottomless brunch", NOW), 1600, False, "America/New_York",
                      near_m=1200)
    assert "known" not in say and "On other days: $25 bottomless mimosas at Brunch House" in say, say


def test_a_reported_chain_promo_never_leads_the_sentence():
    """2026-11-18 chain precision: a chain promo only news reports (rank_find puts it last) is never the lead of
    `say`: with nothing else on the page, the sentence says it is a chain offer first."""
    qp = {"id": "q1", "group": "match_now", "title": "$8 Quarter Pounder with Cheese meal", "chain": True, "third_party": True,
          "venue": {"name": "McDonald's", "distance_m": 300}, "when": {"text": "on now", "status": "on_now"},
          "label": "on now; reported, not confirmed", "trust": "corroborated"}
    say = S._say_find([qp], [], {}, {"status": "fresh"}, "Union Square", I.parse("cheap burgers", NOW), 1600, False,
                      "America/New_York", near_m=1200)
    assert say.startswith("A burger chain offer nearby: "), say
    local = dict(qp, id="l1", title="$12 burger and fries", chain=None, third_party=None, venue={"name": "Joe's", "distance_m": 500},
                 trust="confirmed", label="on now")
    say = S._say_find([local, qp], [], {}, {"status": "fresh"}, "Union Square", I.parse("cheap burgers", NOW), 1600, False,
                      "America/New_York", near_m=1200)
    assert "chain offer nearby" not in say and say.index("Joe's") < say.index("McDonald's"), say
    # (review of #27) a farther row leads and the reported promo on then follows: "No burger deals known" was false
    far = dict(local, id="f1", group="farther", venue={"name": "Wendy's", "distance_m": 2200}, chain=True)
    say = S._say_find([far, qp], [], {}, {"status": "fresh"}, "Union Square", I.parse("cheap burgers", NOW), 1600, False,
                      "America/New_York", near_m=1200)
    assert say.startswith("No local burger deals known within 1.2 km; farther: "), say
    # (2026-12-31) so was it above a chain's own offer nearby, and above a restaurant's: any near row on the page counts
    said = lambda *rows: S._say_find(list(rows), [], {}, {"status": "fresh"}, "Union Square", I.parse("cheap burgers", NOW),  # noqa: E731
                                     1600, False, "America/New_York", near_m=1200)
    own = dict(qp, third_party=None, trust="confirmed", group="match_later")
    assert said(far, own).startswith("No local burger deals known within 1.2 km; farther: "), said(far, own)
    assert said(far, dict(local, group="everyday")).startswith("Few burger deals known within 1.2 km; farther: ")
    assert said(far).startswith("No burger deals known within 1.2 km; farther: "), said(far)


def test_round12_a_city_in_the_words_is_searched_there():
    """9. "dinner in London" from New York answered for New York (only `hint` said why). The geocoder's reading (recorded:
    London is ambiguous from New York because nothing by that name is near) is decided by the one policy: Greater London
    is far more prominent than London, Ontario."""
    london = {"ambiguous": True, "lat": 51.5074, "lon": -0.1278, "label": "Greater London, UK", "kind": "city", "alternatives": [
        {"label": "Greater London, UK", "lat": 51.5074, "lon": -0.1278, "importance": 0.892},
        {"label": "London, ON, Canada", "lat": 42.9837, "lon": -81.2496, "importance": 0.611}]}
    old = venues_stub.geocode_place
    venues_stub.geocode_place = lambda text, near=None: london if text == "London" else None
    try:
        r = S.search(*USQ, when=TUE_NOON, intent="dinner in London")
    finally:
        venues_stub.geocode_place = old
    assert round(r["location"]["lat"], 1) == 51.5 and r["location"]["moved_from"], r["location"]
    assert "London, ON, Canada" in r["hint"] and r["understood"]["place"] == "London", r["hint"]


@real_holidays
def test_round12_review_fixes():
    """PR #9 review: a misspelling one edit from a word and its plural is that word; an excluded item drops only deals
    with nothing else of its kind; deals made for a holiday are not hedged on it, and quiet holidays hedge nothing;
    a deal-type ask is labelled by its type, not "free-item"."""
    from datetime import date
    from dealfinder.atlas import ontology as O
    assert I.parse("tacso", NOW)["items"] == ["taco"] and I.parse("margaritta", NOW)["items"] == ["margarita"]
    v = {"name": "Bar X", "amenity": "restaurant"}
    assert not R.excluded_by({"title": "$5 house wine, $5 draft, $8 well drinks", "venue": v}, {"items": ["beer"]})
    assert R.excluded_by({"title": "$5 select beer", "venue": v}, {"items": ["beer"]})
    assert R.excluded_by({"title": "$8 pizza and a $5 beer", "venue": v}, {"items": ["pizza"]})
    assert not R.excluded_by({"title": "$8 pizza, $9 wings", "venue": v}, {"items": ["pizza"]})
    weekday = {"title": "Mon-Fri $6 drafts", "days": [0, 1, 2, 3, 4]}
    assert R.holiday_doubt(weekday, date(2026, 11, 26)) == "Thanksgiving"
    assert R.holiday_doubt({"title": "Kids half price on Thanksgiving dinner", "days": [3]}, date(2026, 11, 26)) is None
    assert R.holiday_doubt({"title": "$9 wings", "days": [3], "valid_from": "2026-11-23", "valid_to": "2026-11-29"},
                           date(2026, 11, 26)) is None
    assert R.holiday_doubt(weekday, date(2026, 11, 11)) is None and O.holiday_on(date(2026, 10, 12)) is None
    assert O.named_day("veterans day lunch", date(2026, 11, 1)) == (date(2026, 11, 11), "Veterans Day")
    assert S._find_what({"deal_types": ["percent_off"]}) == "percent-off" and S._find_what({"deal_types": ["free"]}) == "free-item"


def test_cold_city_wording_and_breakfast_words():
    """2026-11-18 random-city rolls: judges took McDonald's "since Nov 2, 2026" for an expired offer in 9 cities (a
    start date already past says nothing: dropped; an end date is a term: kept); "omelettes", "hash browns",
    "avocado toast", "french toast" and "banh mi" were not words the ontology knew, so those asks fell back to a
    best-mode list of unrelated chain offers. A happy-hour ask gets no chain pizza."""
    ts = S.tidy_summary
    s = ts("Limited-time $8 Quarter Pounder with Cheese meal at participating US restaurants since Nov 2, 2026; no end "
           "date announced. Excluded from delivery orders", "$8 Quarter Pounder with Cheese meal", [])
    assert s and "Nov 2" not in s and "no end date announced" in s, s
    s = ts("Limited-time combo at participating locations nationwide (launched June 1, 2026, still promoted with the "
           "Nov. 2 winter menu); taxes extra and no end date stated.", "$7 Big Deal Meal", [])
    assert s and "June" not in s and "Nov" not in s and "taxes extra" in s, s
    s = ts("Half-price wings for the playoffs, running through Dec 31 at the bar, dine-in only, not with other offers",
           "Half-price wings", [])
    assert s and "through Dec 31" in s, s
    for q, item in (("best deal on omelettes near me", "omelette"), ("hash browns for breakfast", "hash brown"),
                    ("any specials on avocado toast around here?", "avocado toast"), ("cheap banh mi near me", "banh mi"),
                    ("french toast for breakfast", "french toast")):
        p = I.parse(q, NOW)
        assert p["items"] == [item] and p["mode"] == "find" and not p["leftover"], (q, p)
    pizza = {"deal_id": "ab" * 8, "scope": "brand", "brand_key": "little caesars", "title": "$6.99 large pepperoni pizza",
             "trust": "confirmed", "status": "active", "start_time": "16:00", "end_time": "20:00",
             "venue": {"venue_id": "node/lc", "name": "Little Caesars", "distance_m": 400, "brand_key": "little caesars"},
             "tags": {}}
    now = NOW.replace(hour=17, minute=0)
    res = R.rank_all([pizza], {"now": now, "intent": I.parse("happy hour near me", now)})
    assert not res["deals"] and not res["chains"], res


def _offer(bk, oid, title, price, kind, dayparts, dishes=(), gates=("select_locations",), status="active", tags=None,
           items=None, conf="high"):
    """One chain_offer row (the table the read path uses for chain offers)."""
    con.execute("INSERT OR REPLACE INTO chain_offer (offer_id, brand_key, title, terms, price, items, dishes, windows, "
                "dayparts, offer_kind, deal_type, gates, audience, participating, sources, checked_at, confidence, status, "
                "first_seen, categories, tags) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (oid, bk, title, title, price, json.dumps(items or [{"name": title.lower(), "price": price}]),
                 json.dumps(list(dishes)), json.dumps([{"days": None, "start_time": None, "end_time": None}]),
                 json.dumps(list(dayparts)), kind, "bundle", json.dumps(sorted(gates)), "[]",
                 int("select_locations" in gates), json.dumps([{"url": f"https://www.{bk}.example/deals", "kind": "brand_site",
                                                               "quote": title.lower(), "page_confirmed": 1,
                                                               "checked_at": store.now_iso()}]),
                 store.now_iso(), conf, status, store.now_iso(), json.dumps(["food"]),
                 json.dumps(tags or {"basis": ["bundle_price", "hours_unstated"]})))


def test_chain_table_read_path_fixes_the_live_misses():
    """(chain table PR) Chain offers come from the chain offer table, typed, and the `deals` brand rows are not read
    (always since 2026-11-23; the ATLAS_CHAIN_TABLE switch is gone). The live misses of 2026-11-19 (apply-venues.md, PR #36 run), on fixtures:
    - "cheap breakfast" next to a McDonald's leads with its $4 breakfast meal as a deal (a limited-time meal; the
      deals row read it as an "everyday combo"), and the branded local bakeries are not chains;
    - "burgers" there returns the $8 Quarter Pounder meal walk-in, at participating locations;
    - Dairy Queen's $8 meal is labelled as needing a rewards account; Checkers' sign-up BOGO (excluded) is never
      served though its deals row is active; an uncertain offer is labelled and never leads."""
    b = _area(44.0, -115.2)
    mcd = venue(b, 300, 0, "McDonald's", brand="mcd", oh="24/7", amenity="fast_food")
    bakery = venue(b, 40, 0, "Breads Bakery", brand="breads bakery", oh="Mo-Su 07:00-20:00", amenity="cafe")
    pub = venue(b, 900, 0, "Bagel Pub", brand="bagel pub", oh="Mo-Su 06:00-16:00", amenity="cafe")
    deal(bakery, "$9.05 Egg salad sandwich", dayparts=("breakfast",), cats=("food",), start=None, end=None,
         basis=("everyday_value",), deal_type="everyday")
    deal(pub, "$2 Plain bagel", dayparts=("breakfast",), cats=("food",), start=None, end=None, basis=("everyday_value",),
         deal_type="everyday")
    # today's deals row: the $4 meal read as a bundle with no time-limited basis (served as "everyday price")
    deal(None, "$4 breakfast meal: sausage McMuffin with hash browns and small coffee", scope="brand", brand="mcd", start=None,
         end=None, dayparts=("breakfast",), cats=("food",), basis=("bundle_price", "hours_unstated"), deal_type="bundle")
    _offer("mcd", "t-mcd-4", "$4 breakfast meal: sausage McMuffin with hash browns and small coffee", 4.0, "lto",
           ["breakfast"], ["egg mcmuffin", "hash brown", "coffee"])
    _offer("mcd", "t-mcd-u3", "Under $3 menu: hash browns, McDouble and more", 3.0, "standing",
           ["breakfast", "lunch", "dinner"], ["hash brown", "mcdouble"], tags={"basis": ["standing_value_menu"]})
    _offer("mcd", "t-mcd-qpc", "$8 Quarter Pounder with Cheese meal with medium fries and a drink", 8.0, "lto",
           ["lunch", "dinner"], ["quarter pounder", "fries", "soda"])
    _offer("mcd", "t-mcd-x", "Free McFlurry for new app members", 0.0, None, ["lunch"], ["mcflurry"],
           gates=("app", "new_customer"), status="excluded")
    dq = venue(b, 500, 300, "Dairy Queen", brand="dairy queen", oh="24/7", amenity="fast_food")
    _offer("dairy queen", "t-dq-8", "$8 Meal Deal: cheeseburger or chicken strips, fries, drink and sundae", 8.0, "lto",
           ["lunch", "dinner"], ["chicken tenders", "fries", "sundae"], gates=("loyalty",))
    chk = venue(b, 600, -300, "Checkers", brand="checkers", oh="24/7", amenity="fast_food")
    deal(None, "BOGO burgers and sandwiches", scope="brand", brand="checkers", start=None, end=None, dayparts=("lunch",),
         cats=("food",), deal_type="bogo")
    _offer("checkers", "t-chk-bogo", "BOGO burgers and sandwiches", 0.0, None, ["lunch"], ["burger"],
           gates=("signup",), status="excluded")
    _offer("checkers", "t-chk-new", "$3 cheeseburger meal", 3.0, "lto", ["lunch"], ["cheeseburger"], status="uncertain")
    con.commit()
    try:
        r = S.search(*b, when=local(b, 8), intent="cheap breakfast", limit=25)
        assert r["deals"] and r["deals"][0]["title"].startswith("$4 breakfast meal"), titles(r)
        lead = r["deals"][0]
        assert lead.get("chain") is True and "everyday" not in (lead.get("label") or "") and not lead.get("needs"), lead
        by = {d["venue"]["name"]: d for d in r["deals"] + (r.get("menu_prices") or [])}
        # ((2026-12-07) the $9.05 sandwich is a plain menu price: listed under menu_prices, still not a chain row)
        assert "chain" not in by["Breads Bakery"] and "chain" not in by.get("Bagel Pub", {}), by.keys()
        r = S.search(*b, when=local(b, 12, 30), intent="quarter pounder", limit=25)
        q = next(d for d in r["deals"] if "Quarter Pounder" in d["title"])
        assert not q.get("needs") and "participating" in (q.get("area_note") or ""), q
        r = S.search(*b, when=local(b, 12, 30), intent="chicken strips", limit=25)
        d8 = next(d for d in r["deals"] + r.get("chains", []) if d["title"].startswith("$8 Meal Deal"))
        assert d8.get("needs") == "a rewards account", d8
        r = S.search(*b, when=local(b, 12, 30), intent="burgers", limit=25)
        every = r["deals"] + r.get("chains", []) + r.get("alternatives", [])
        assert not any("BOGO" in d["title"] or "McFlurry" in d["title"] for d in every), [d["title"] for d in every]
        unc = [d for d in every if d["title"] == "$3 cheeseburger meal"]
        assert unc and r["deals"][0]["title"] != "$3 cheeseburger meal" and all(d["trust_label"].startswith("From the brand's own site, last checked") for d in unc), unc
    finally:
        for v in (mcd, bakery, pub, dq, chk):
            con.execute("DELETE FROM venues WHERE venue_id=?", (v,))
        con.execute("DELETE FROM chain_offer WHERE offer_id LIKE 't-%'")
        con.commit()


def _hh_offer(bk, oid, title, items, windows, terms=""):
    con.execute("INSERT OR REPLACE INTO chain_offer (offer_id, brand_key, title, terms, price, items, dishes, windows, "
                "dayparts, offer_kind, deal_type, gates, audience, participating, sources, checked_at, confidence, status, "
                "first_seen, categories, tags) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (oid, bk, title, terms, items[0]["price"], json.dumps(items), json.dumps(["beer", "margarita"]),
                 json.dumps(windows), json.dumps(["happy_hour"]), "happy_hour", "happy_hour", json.dumps(["dine_in"]), "[]",
                 1, json.dumps([{"url": f"https://www.{bk.replace(' ', '')}.example/happy-hour", "kind": "brand_site",
                                 "quote": title.lower(), "page_confirmed": 1, "checked_at": store.now_iso()}]),
                 store.now_iso(), "high", "active", store.now_iso(), json.dumps(["drinks", "food"]),
                 json.dumps({"basis": ["special_price"], "caveat": ["participating_locations"], "item": ["beer", "margarita"]})))


def test_chain_happy_hours_stated_lead_varying_are_alternatives_and_state_law():
    """(2026-11-20, chain happy hours) From the chain table: a chain happy hour whose page states its hours for
    every location (Buffalo Wild Wings, Mon-Fri 3-6pm) is served, and can be the first row, when it is on at the asked
    time (it was skipped silently before: its `days` list made the profile key unhashable); one whose times vary by
    location (Chili's) is offered among the alternatives with "times vary by location; check this branch", never as a
    row of the answer; in Utah the drink-only one is not served at all and the mixed one serves only its food prices,
    with the law said."""
    win = [{"days": [0, 1, 2, 3, 4], "days_basis": "stated", "start_time": "15:00", "end_time": "18:00", "hours_basis": "stated"}]
    vary = [{"days": None, "days_basis": "daily", "start_time": None, "end_time": None, "hours_basis": "unstated"}]
    added = []
    try:
        for name, pt in (("idaho", (44.3, -114.9)), ("utah", (40.76, -111.89))):
            b = _area(*pt)
            added += [venue(b, 300, 0, "Buffalo Wild Wings", brand="buffalo wild wings", oh="Mo-Su 11:00-24:00", amenity="restaurant"),
                      venue(b, 500, 200, "Chili's", brand="chilis", oh="Mo-Su 11:00-23:00", amenity="restaurant")]
        _hh_offer("buffalo wild wings", "t-hh-bww", "Happy hour Mon-Fri 3-6pm: $6 strawberry margarita, $5 mozzarella sticks",
                  [{"name": "strawberry margarita", "price": 6.0}, {"name": "mozzarella sticks", "price": 5.0}], win,
                  "Monday through Friday only. At participating locations. Dine-in only.")
        _hh_offer("chilis", "t-hh-chilis", "Happy hour: $3 select beers, $7 tequila classic margarita",
                  [{"name": "16 oz. bud light", "price": 3.0}, {"name": "tequila classic margarita", "price": 7.0}], vary,
                  "happy hour prices and availability vary by location, so see your local chili's for details")
        con.commit()
        b = _area(44.3, -114.9)
        r = S.search(*b, when=on_weekday(b, 2, 16, 30), intent="happy hour near me", fields="full")
        rows = r["deals"] + r.get("chains", []) + r.get("also", [])
        assert rows and rows[0]["venue"]["name"] == "Buffalo Wild Wings" and "mozzarella" in rows[0]["title"], \
            [(d["venue"]["name"], d["title"]) for d in rows]
        assert not any(d["venue"]["name"] == "Chili's" for d in rows), [d["title"] for d in rows]
        alt = [a for a in r.get("alternatives", []) if a["venue"]["name"] == "Chili's"]
        assert alt and alt[0]["alt"] == "times_vary" and "times vary by location" in alt[0]["label"], r.get("alternatives")
        assert "vary by location" in alt[0]["when"]["text"] and "check" not in alt[0]["when"]["text"] and "likely on" not in alt[0]["when"]["text"], alt[0]["when"]
        assert "vary" in (alt[0].get("area_note") or ""), alt[0]
        u = _area(40.76, -111.89)
        r = S.search(*u, when=on_weekday(u, 2, 16, 30), intent="happy hour near me", fields="full")
        every = r["deals"] + r.get("chains", []) + r.get("also", []) + r.get("alternatives", [])
        assert not any(d["venue"]["name"] == "Chili's" for d in every), [d["title"] for d in every]
        assert not any("margarita" in d["title"].lower() for d in every), [d["title"] for d in every]
        # (the food-only row is attached as such; a $5 appetizer alone may rank too low to be shown)
        att = [d for d in S.read_graph(*u, 2600)[1] if d.get("brand_key") == "buffalo wild wings"]
        assert att and att[0]["title"].startswith("Happy hour food: mozzarella sticks") and att[0]["law"]["state"] == "UT", att
        assert "32B-5-305" in (S.area_note(att[0]) or ""), S.area_note(att[0])
    finally:
        for v in added:
            con.execute("DELETE FROM venues WHERE venue_id=?", (v,))
        con.execute("DELETE FROM chain_offer WHERE offer_id LIKE 't-hh-%'")
        con.commit()


def test_review52_find_mode_chain_offer_on_another_day_is_an_alternative():
    """(review of PR #52) Once chain offers with stated days were served (the `_pk` fix), Chipotle's rewards BOGO for
    Wed Nov 25 5-9pm led a Friday "tacos" ask as its only row (blind panel: wrong). In find mode too, a chain offer on
    another day is a labelled `next_on` alternative, never the answer; on its day it is the answer."""
    added = []
    try:
        b = _area(44.9, -116.1)
        added.append(venue(b, 300, 0, "Chipotle", brand="chipotle", oh="Mo-Su 10:45-22:00", amenity="fast_food"))
        con.execute("INSERT OR REPLACE INTO chain_offer (offer_id, brand_key, title, terms, price, items, dishes, windows, "
                    "dayparts, offer_kind, deal_type, gates, audience, participating, sources, checked_at, confidence, "
                    "status, first_seen, categories, tags) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    ("t-r52-tacos", "chipotle", "$2 tacos every Wednesday 5-9pm", "In restaurant, Wednesday 5-9pm.", 2.0,
                     json.dumps([{"name": "taco", "price": 2.0}]), json.dumps(["taco"]),
                     json.dumps([{"days": [2], "days_basis": "stated", "start_time": "17:00", "end_time": "21:00",
                                  "hours_basis": "stated"}]),
                     json.dumps(["dinner"]), "standing", "special", "[]", "[]", 0,
                     json.dumps([{"url": "https://www.chipotle.example/tacos", "kind": "brand_site", "quote": "$2 tacos",
                                  "page_confirmed": 1, "checked_at": store.now_iso()}]),
                     store.now_iso(), "high", "active", store.now_iso(), json.dumps(["food"]),
                     json.dumps({"basis": ["special_price"], "item": ["taco"]})))
        con.commit()
        r = S.search(*b, when=on_weekday(b, 2, 18, 0), intent="any tacos specials around here?", fields="full")
        assert any(d["venue"]["name"] == "Chipotle" for d in r["deals"] + r.get("chains", [])), r["say"]
        r = S.search(*b, when=on_weekday(b, 4, 19, 30), intent="any tacos specials around here?", fields="full")
        rows = r["deals"] + r.get("chains", [])
        assert not any(d["venue"]["name"] == "Chipotle" for d in rows), [(d["venue"]["name"], d["title"]) for d in rows]
        alt = [a for a in r.get("alternatives", []) if a["venue"]["name"] == "Chipotle"]
        assert alt and alt[0]["alt"] == "next_on" and "next Wed" in alt[0]["label"], r.get("alternatives")
        assert "another day" in r["say"] and "Wed" in r["say"], r["say"]
    finally:
        for v in added:
            con.execute("DELETE FROM venues WHERE venue_id=?", (v,))
        con.execute("DELETE FROM chain_offer WHERE offer_id LIKE 't-r52-%'")
        con.commit()


def _tier(did, tier):
    con.execute("INSERT OR REPLACE INTO deal_tier (deal_id, tier, page_checked, src, rule_v, at) VALUES (?,?,?,?,?,?)",
                (did, tier, store.now_iso(), "page", 5, store.now_iso()))


def _drop_area(added, deal_ids=()):
    for d in deal_ids:
        con.execute("DELETE FROM deal_tier WHERE deal_id=?", (d,))
        con.execute("DELETE FROM deals WHERE deal_id=?", (d,))
    for v in added:
        con.execute("DELETE FROM venues WHERE venue_id=?", (v,))
    con.commit()


def test_after78_a_listed_window_lead_states_its_window_and_where_it_stands():
    """(2026-11-27, after #78) A `stated` row whose days and hours the rolling specials parser read off the venue's
    own dated listing (Chief's Da Crab Shack, Mon & Wed-Fri 2-5pm, asked at 1:25pm) was served as window "now",
    "times not confirmed". It now states its window and where it stands, attributed to the listing, and stays a lead
    (status "unconfirmed", never the confirmed wording). Any other stated row keeps the old wording."""
    b = (36.3101, -115.3402)
    added, ids = [], []
    try:
        v = venue(b, 40, 0, "Crab Test Shack", oh="Mo-Su 11:00-21:00", amenity="restaurant")
        added.append(v)
        hh = deal(v, "Happy hour 20% off appetizers, $5 beers, Mon & Wed-Fri 2-5pm", start="14:00", end="17:00",
                  days=[0, 2, 3, 4], items=[{"name": "beers", "price": 5}])
        other = deal(v, "Happy hour $6 wells, Mon & Wed-Fri 1:30-4pm", start="13:30", end="16:00", days=[0, 2, 3, 4],
                     items=[{"name": "wells", "price": 6}], deal_type="price_point")
        ids = [hh, other]
        assert hh != other
        con.execute("UPDATE deals SET found_by='rolling:crabtest.example/specials' WHERE deal_id=?", (hh,))
        _tier(hh, "stated"), _tier(other, "stated")
        con.commit()

        def when_of(did, at):
            r = S.search(*b, when=at, intent="Crab Test Shack", fields="full", discover=False)
            return next(d["when"] for d in r["deals"] if d["id"] == did), r

        w, r = when_of(hh, on_weekday(b, 2, 13, 25))           # Wednesday 1:25pm: starts in 35 minutes
        assert w["status"] == "unconfirmed" and w["listed_status"] == "starts_soon" and w["window"] == "later", w
        assert w["text"].startswith("starts at 2pm, until 5pm") and "not confirmed" not in w["text"], w
        assert w.get("schedule") and "2-5pm" in w["schedule"] and w.get("minutes") == 35, w
        row = next(d for d in r["deals"] if d["id"] == hh)
        assert row["tier"] == "stated" and "lists it" in row["trust_label"] and "Per " not in row["trust_label"], row
        w, _ = when_of(hh, on_weekday(b, 2, 14, 30))           # inside the window
        assert w["listed_status"] == "on_now" and w["window"] == "now" and w["text"].startswith("on now until 5pm"), w
        w, _ = when_of(hh, on_weekday(b, 1, 14, 30))           # Tuesday: not listed that day
        assert w["listed_status"] == "other_day" and w["window"] == "other" and "2-5pm" in w["text"], w
        w, _ = when_of(hh, on_weekday(b, 2, 18, 0))            # after it ended
        assert w["window"] != "now" and w["listed_status"] != "on_now", w
        # a stated row the parser did not read keeps the lead wording (its times are not the page's structure) ...
        w, _ = when_of(other, on_weekday(b, 2, 13, 45))
        # (2026-12-15) a day-limited row names its days first: "Wed only; times not confirmed; ..."
        assert "listed_status" not in w and not re.search("not confirmed|check before", w["text"]) and w["window"] == "now", w
        # ... except that one whose stored start is still ahead says that start (2026-12-15, NYC wedge eval: five such
        # rows at a 3:35pm ask were judged not on for want of it, and all five starts were right)
        w, _ = when_of(other, on_weekday(b, 2, 13, 0))
        assert "listed_status" not in w and w["window"] == "later", w
        assert w["text"].startswith("starts at 1:30pm, until 4pm") and "not confirmed" not in w["text"] and w.get("schedule"), w
        assert S.listed_windows({"found_by": "rolling:x", "start_time": "14:00", "end_time": "17:00"})
        assert not S.listed_windows({"found_by": "rolling:x", "start_time": "14:00", "end_time": None})
        assert not S.listed_windows({"found_by": "refresh", "start_time": "14:00", "end_time": "17:00"})
    finally:
        _drop_area(added, ids)


@real_holidays
def test_review79_listed_windows_on_a_holiday_past_midnight_and_on_now_first():
    """(review of #79) (a) On a holiday rank hedges a listed window ("may not run on the holiday"); it was then worded
    "listed for another time" with window "other" while it was listed for that very time: it now keeps the holiday
    words and where the window stands (listed_status, starts_soon -> later). (b) A parser window that runs past
    midnight into the next afternoon ("Wed 11pm-6pm", a page's slip read literally) is not stated as listed. (c) In
    the on-now tiers a row that has not started yet follows the rows that are on (ATLAS_ON_NOW_FIRST)."""
    b = (36.4101, -115.3402)
    added, ids = [], []
    try:
        v = venue(b, 40, 0, "Holiday Test Tavern", oh="Mo-Su 10:00-23:00", amenity="bar")
        added.append(v)
        tz = ZoneInfo(_tz_of(*b))
        today = datetime.now(tz).date()
        hol = next(today + timedelta(days=i) for i in range(1, 400) if _ONT.holiday_on(today + timedelta(days=i)))
        hh = deal(v, "Happy hour $5 beers, 2-5pm", start="14:00", end="17:00", days=[hol.weekday()],
                  items=[{"name": "beers", "price": 5}])
        slip = deal(v, "Half off apps in the bar, Wed 11pm-6pm", start="23:00", end="18:00", days=[2],
                    items=[{"name": "apps", "price": 6}], deal_type="percent_off")
        ids = [hh, slip]
        con.execute("UPDATE deals SET found_by='rolling:holidaytest.example/specials' WHERE deal_id IN (?,?)", (hh, slip))
        _tier(hh, "stated"), _tier(slip, "stated")
        con.commit()

        def when_of(did, at):
            r = S.search(*b, when=at, intent="Holiday Test Tavern", fields="full", discover=False, strict_when=False)
            return next(d["when"] for d in r["deals"] if d["id"] == did)

        at = lambda h, m: datetime(hol.year, hol.month, hol.day, h, m).strftime("%Y-%m-%dT%H:%M:%S")  # noqa: E731
        w = when_of(hh, at(14, 30))
        assert w.get("holiday") and w["listed_status"] in ("on_now", "on_then") and w["window"] == "now", w
        assert f"may not run on {w['holiday']}" in w["text"] and "another time" not in w["text"], w
        assert "_standing" not in w, w
        w = when_of(hh, at(13, 25))
        assert w["listed_status"] == "starts_soon" and w["window"] == "later" and w.get("holiday"), w
        assert not S.listed_windows({"found_by": "rolling:x", "start_time": "23:00", "end_time": "18:00"})
        assert S.listed_windows({"found_by": "rolling:x", "start_time": "21:00", "end_time": "01:30"})
        w = when_of(slip, on_weekday(b, 2, 23, 30) if not REAL_HOLIDAY_ON(date.fromisoformat(on_weekday(b, 2, 0)[:10]))
                    else (datetime.fromisoformat(on_weekday(b, 2, 23, 30)) + timedelta(days=7)).isoformat())
        # (2026-12-15) a day-limited row names its days first: "Wed only; times not confirmed; ..."
        assert "listed_status" not in w and not re.search("not confirmed|check before", w["text"]), w
    finally:
        _drop_area(added, ids)
    # (c) two walkable rows of one tier: the one that starts in 35 minutes no longer leads the one that is on
    b = (36.5101, -115.3402)
    added, ids = [], []
    try:
        v1 = venue(b, 60, 0, "Soon Bar", oh="Mo-Su 10:00-23:00", amenity="bar")
        v2 = venue(b, 120, 0, "Now Bar", oh="Mo-Su 10:00-23:00", amenity="bar")
        added += [v1, v2]
        soon = deal(v1, "Happy hour half off everything, $3 drafts, $4 wells", start="14:00", end="18:00",
                    items=[{"name": "drafts", "price": 3}, {"name": "wells", "price": 4}], deal_type="percent_off")
        now = deal(v2, "Happy hour $6 drafts", start="12:00", end="17:00", items=[{"name": "drafts", "price": 6}])
        ids = [soon, now]
        con.commit()
        d0 = datetime.fromisoformat(on_weekday(b, 2, 13, 25))
        if REAL_HOLIDAY_ON(d0.date()):
            d0 += timedelta(days=7)
        r = S.search(*b, when=d0.strftime("%Y-%m-%dT%H:%M:%S"), discover=False, fields="full")
        order = [d["id"] for d in r["deals"] if d["id"] in ids]
        assert order == [now, soon], (order, [(d["venue"]["name"], d["when"]["status"]) for d in r["deals"]])
        below = next(d for d in r["deals"] if d["id"] == soon)["why"].get("below", "")
        assert "on now" in below, below
    finally:
        _drop_area(added, ids)


def test_le_coq_a_confirmed_late_night_happy_hour_answers_happy_hour_and_beats_its_stated_sibling():
    """(2026-11-23, challenger round 4) Le Coq's confirmed "Late-night happy hour 8:30-11:30pm Fri & Sat" was not
    returned for "happy hour" on Friday at 9pm: a stated window had to overlap 2-7pm to be a happy hour, so the
    venue's Tue-Thu sibling (another day) stood for it and the answer was blank; and a stated sibling with other hours
    and a price was never weaker than the confirmed row (both trust "confirmed"). A happy hour by its own name now
    runs when its page says, and a stated copy overlapping a confirmed-tier row of the same kind gives way to it."""
    b = (36.2101, -115.2402)
    added, ids = [], []
    try:
        v = venue(b, 40, 0, "Coq Test Supper Club", oh="Mo-Su 17:00-22:00", amenity="restaurant")
        added.append(v)
        late = deal(v, "Late-night happy hour 8:30-11:30pm Fri & Sat", start="20:30", end="23:30", days=[4, 5],
                    dayparts=("happy_hour", "late_night"))
        tue = deal(v, "Happy hour: $20 happy meal, $15 burgers, $5 frites, $7 beer", start=None, end=None, days=[1, 2, 3],
                   price=20.0)
        sib = deal(v, "Happy hour: $20 happy meal, $15 burgers, $5 frites, $7 beer", start="22:00", end="23:30",
                   days=[4, 5], price=20.0)
        ids = [late, tue, sib]
        _tier(late, "confirmed"), _tier(tue, "stated"), _tier(sib, "stated")
        v2 = venue(b, 300, 0, "Six To Eight Tap", oh="Mo-Su 12:00-24:00")
        added.append(v2)
        six = deal(v2, "Happy hour 6-8pm: $5 drafts", start="18:00", end="20:00", days=[0, 1, 2, 3, 4, 5, 6])
        ids.append(six)
        _tier(six, "confirmed")
        con.commit()
        r = S.search(*b, when=on_weekday(b, 4, 21, 0), intent="happy hour near me", fields="full", discover=False)
        assert r["deals"] and r["deals"][0]["id"] == late, [(d["venue"]["name"], d["title"]) for d in r["deals"]]
        assert not any(d["id"] == sib for d in r["deals"]), "the stated copy with other hours gives way to the confirmed row"
        assert "Late-night happy hour" in r["say"], r["say"]
        # a 6-8pm happy hour is a happy hour (it overlapped the 2-7pm range by only an hour, so it never matched)
        r = S.search(*b, when=on_weekday(b, 2, 18, 30), intent="happy hour near me", fields="full", discover=False)
        assert any(d["id"] == six for d in r["deals"]), [(d["venue"]["name"], d["title"]) for d in r["deals"]]
        assert R.own_happy_hour({"title": "Reverse happy hour 10pm-close"}) and not R.own_happy_hour({"title": "$5 drafts"})
        # (review of #55) a row whose title names other hours than it stored is not widened ("Bar-area happy hour
        # 3-6pm" stored from 9pm); a title naming the stored start, or no hours, is
        bad = {"title": "Bar-area happy hour 3-6pm: half-price appetizers", "deal_type": "happy_hour",
               "start_time": "21:00", "end_time": None}
        assert R.title_hours_disagree(bad) and not R.daypart_match1(bad, ["happy_hour"], date(2026, 12, 1), {})
        assert not R.title_hours_disagree({"title": "Happy hour daily 3-7pm and 10pm-close", "start_time": "22:00"})
        assert not R.title_hours_disagree({"title": "Late-night happy hour 8:30-11:30pm Fri & Sat", "start_time": "20:30"})
        assert not R.title_hours_disagree({"title": "Happy hour", "start_time": "22:00"})
        assert S._near_text(2500, "America/New_York") == "1.5 mi" and S._near_text(2500, "Europe/Paris") == "2.5 km"
        # (review of #55) the map's "Buffalo Wild Wings 'GO'" (a closing quote) is the takeout format too
        assert R._TAKEOUT_FORMAT.search("Buffalo Wild Wings 'GO'") and not R._TAKEOUT_FORMAT.search("Gogo Curry")
    finally:
        _drop_area(added, ids)


def test_far_ring_serves_a_fitting_offer_on_then_out_to_5km_as_a_row_said_as_a_drive():
    """(2026-11-23, challenger round 4, rec. 2) Nothing fitting is on within the answer's circle: a fitting offer on
    then 2.5-5 km away is a deal row (not only an alternative beside `deals: []`), its distance and drive said in the
    row and in `say`, never called a walk. An answer with a near row is unchanged; a caller's radius is kept to; a
    stated lead, an app offer and another day's offer are not served this way; ATLAS_FAR_RING=0 turns it off."""
    b = (36.0502, -115.4402)
    added, ids = [], []
    try:
        v = venue(b, 3500, 0, "Ring Road Tavern", oh="Mo-Su 11:00-24:00")
        added.append(v)
        far = deal(v, "Happy hour 3-7pm: $4 drafts, $6 wells", start="15:00", end="19:00", days=[0, 1, 2, 3, 4, 5, 6])
        _tier(far, "confirmed")
        # (2026-12-15) the lead and the other day's offer sit past FILL_M (2 miles): inside it a short page is filled
        v2 = venue(b, 3600, 300, "Lead Only Lounge", oh="Mo-Su 11:00-24:00")
        added.append(v2)
        lead = deal(v2, "Happy hour 3-7pm: $3 drafts", start="15:00", end="19:00", days=[0, 1, 2, 3, 4, 5, 6])
        _tier(lead, "stated")
        v3 = venue(b, 3400, -300, "Monday Only Pub", oh="Mo-Su 11:00-24:00")
        added.append(v3)
        mon = deal(v3, "Monday happy hour 3-7pm: $2 drafts", start="15:00", end="19:00", days=[0])
        _tier(mon, "confirmed")
        venue(b, 100, 0, "Near Bar No Deals")
        added.append(f"node/{_n[0]}")
        ids = [far, lead, mon]
        con.commit()
        when = on_weekday(b, 2, 17, 0)
        r = S.search(*b, when=when, intent="happy hour near me", fields="full", discover=False)
        assert r["deals"] and r["deals"][0]["id"] == far and r["deals"][0].get("far_ring"), \
            [(d["venue"]["name"], d.get("far_ring")) for d in r["deals"]]
        assert len(r["deals"]) == 1, "the stated lead and the other day's offer are not ring rows"
        row = r["deals"][0]
        assert "farther" in row["label"] and "min by car" in row["label"] and row["venue"]["drive_min"] >= 5, row
        assert "farther" in r["say"] and "mi away" in r["say"] and "min by car" in r["say"], r["say"]
        assert "walk" not in r["say"].split("farther")[1], r["say"]
        assert r["location"]["far_from_m"] in (1600, 2500) and r["worth_mentioning"] is False, r["location"]
        assert len(r["say"]) <= S.SAY_MAX
        # a caller's radius is kept to
        r = S.search(*b, when=when, intent="happy hour near me", radius_m=1600, discover=False)
        assert not r["deals"], [d["title"] for d in r["deals"]]
        # off by the switch
        os.environ["ATLAS_FAR_RING"] = "0"
        r = S.search(*b, when=when, intent="happy hour near me", discover=False)
        assert not r["deals"] and any(a["alt"] == "farther" for a in r.get("alternatives", [])), r.get("alternatives")
        os.environ.pop("ATLAS_FAR_RING")
        # a near row on then: the answer is unchanged
        vn = venue(b, 200, 0, "Near Happy Bar", oh="Mo-Su 11:00-24:00")
        added.append(vn)
        near = deal(vn, "Happy hour 4-7pm: $5 drafts", start="16:00", end="19:00", days=[0, 1, 2, 3, 4, 5, 6])
        _tier(near, "confirmed")
        ids.append(near)
        con.commit()
        r = S.search(*b, when=when, intent="happy hour near me", discover=False)
        assert r["deals"][0]["id"] == near and not any(d.get("far_ring") for d in r["deals"]), r["say"]
        assert S.drive_min(2600) == 10 and S.drive_min(4900) == 15 and S.drive_min(100) == 5
    finally:
        os.environ.pop("ATLAS_FAR_RING", None)
        _drop_area(added, ids)


def test_coverage_comes_from_site_reads_and_onboarded_areas_not_only_the_cell_ledger():
    """(2026-11-23, challenger round 4, rec. 3) 66 of 120 NYC / San Diego answers said "This area has not been
    searched yet" with every venue site read: coverage read only the cell-job ledger. Where the ledger has no row,
    the share of the circle's venue websites read (page_watch) decides, and the answer says what was read and when;
    where no site was ever read the old wording stands; in an onboarded city whose venues list no website the answer
    says there was nothing to read."""
    b = (36.3303, -115.6404)
    added = []
    try:
        for i in range(4):
            added.append(venue(b, 100 * i, 50, f"Read Site {i}", website=f"https://read{i}.example/"))
        added.append(venue(b, 450, 50, "Unread Site", website="https://unread.example/"))
        added.append(venue(b, 500, 50, "Chain Branch", brand="tacochain", website="https://tacochain.example/"))
        S._READS["until"] = 0.0
        r = S.search(*b, when=on_weekday(b, 1, 17, 0), intent="happy hour near me", discover=False)
        assert r["coverage"]["status"] == "partial" and "not been checked" in r["say"], (r["coverage"], r["say"])
        for i in range(4):
            con.execute("INSERT OR REPLACE INTO page_watch (url, scope, owner, outcome, checked_at) VALUES (?,?,?,?,?)",
                        (f"https://read{i}.example/happy-hour", "venue", added[i], "screened_none", store.now_iso()))
        con.commit()
        S._READS["until"] = 0.0
        r = S.search(*b, when=on_weekday(b, 1, 17, 0), intent="happy hour near me", discover=False)
        cv = r["coverage"]
        assert cv["status"] == "fresh" and cv["basis"] == "site_reads" and cv["sites"]["with_website"] == 5 \
            and cv["sites"]["read"] == 4, cv
        assert "not been checked" not in r["say"] and "4 of 5 venue websites" in r["say"], r["say"]
        assert "4 of the 5 venue websites" in cv["note"], cv
        # a screen that could not read a site (refused, robots, failed ...) is no read, and neither is a dead or parked
        # one (2026-12-22: they left the count, and a circle with most of its sites dead was "fresh"): 4 read of 6
        added.append(venue(b, 470, 50, "Dead Site", website="https://deadsite.example/"))
        con.execute("INSERT OR REPLACE INTO page_watch (url, scope, owner, outcome, error, checked_at) VALUES (?,?,?,?,?,?)",
                    ("https://unread.example/", "venue", added[4], "screened_none", "refused", store.now_iso()))
        con.execute("INSERT OR REPLACE INTO page_watch (url, scope, owner, outcome, error, checked_at) VALUES (?,?,?,?,?,?)",
                    ("https://deadsite.example/", "venue", added[-1], "screened_none", "dead", store.now_iso()))
        con.commit()
        S._READS["until"] = 0.0
        cv = S.search(*b, when=on_weekday(b, 1, 17, 0), intent="happy hour near me", discover=False)["coverage"]
        assert cv["sites"]["with_website"] == 6 and cv["sites"]["read"] == 4 and cv["status"] == "fresh", cv
        for i in range(3):
            added.append(venue(b, 480 + 5 * i, 50, f"Gone Quiet {i}", website=f"https://quiet{i}.example/"))
            con.execute("INSERT OR REPLACE INTO page_watch (url, scope, owner, outcome, error, checked_at) VALUES (?,?,?,?,?,?)",
                        (f"https://quiet{i}.example/", "venue", added[-1], "screened_none", "dead", store.now_iso()))
        con.commit()
        S._READS["until"] = 0.0
        r = S.search(*b, when=on_weekday(b, 1, 17, 0), intent="happy hour near me", discover=False)
        cv = r["coverage"]
        assert cv["status"] == "partial" and cv["note"].startswith("Most local spots here have not been checked") \
            and "4 of the 9 venue websites" in cv["note"], cv
        # one read dead three times in a row is gone, and so is a parked name: no site to read (2026-12-22, second review)
        con.execute("UPDATE page_watch SET checks=3 WHERE url IN ('https://quiet0.example/', 'https://quiet1.example/')")
        con.execute("UPDATE page_watch SET error='parked' WHERE url='https://quiet2.example/'")
        con.commit()
        S._READS["until"] = 0.0
        cv = S.search(*b, when=on_weekday(b, 1, 17, 0), intent="happy hour near me", discover=False)["coverage"]
        assert cv["status"] == "fresh" and cv["sites"]["with_website"] == 6, cv
        # an onboarded city where the venues here list no website: nothing to read, said as such
        nb = (36.4505, -115.8406)
        added.append(venue(nb, 50, 0, "No Site Diner", amenity="restaurant"))
        tile = f"{int(nb[0] // 0.03)}_{int(nb[1] // 0.03)}"
        con.execute("INSERT OR REPLACE INTO onboarded_area (area_key, name, status, tiles, last_run_at) VALUES (?,?,?,?,?)",
                    ("test:nosite", "Testville, NV", "complete", json.dumps([tile]), store.now_iso()))
        con.commit()
        S._READS["until"] = 0.0
        r = S.search(*nb, when=on_weekday(nb, 1, 19, 0), intent="pizza special for dinner", discover=False)
        assert r["coverage"]["status"] == "fresh" and r["coverage"]["area"] == "Testville, NV", r["coverage"]
        assert "lists its own website" in r["say"] and "not been checked" not in r["say"], r["say"]
        # (review of #74) ... current only while the city's read is: onboarded 40 days ago and never since -> stale
        con.execute("UPDATE onboarded_area SET last_run_at=? WHERE area_key='test:nosite'",
                    ((datetime.now(timezone.utc) - timedelta(days=40)).isoformat(timespec="seconds"),))
        con.commit()
        S._READS["until"] = 0.0
        r = S.search(*nb, when=on_weekday(nb, 1, 19, 0), intent="pizza special for dinner", discover=False)
        assert r["coverage"]["status"] == "stale", r["coverage"]
    finally:
        con.execute("DELETE FROM page_watch WHERE url LIKE 'https://read%.example/%' OR url IN "
                    "('https://unread.example/', 'https://deadsite.example/')")
        con.execute("DELETE FROM onboarded_area WHERE area_key='test:nosite'")
        S._READS["until"] = 0.0
        _drop_area(added)


def test_cell_ledger_rows_are_not_read_and_an_onboarding_rebuilds_the_read_index():
    """(2026-11-26, op68) NYC after the morning refresh and Philadelphia 18 s after its onboarding were served `stale`
    with no basis: a cell row the removed ask-time discovery left (11-17, 11-10) said "searched more than a week ago".
    #71 let the newer of the two times decide; since 2026-11-26 the ledger is not read at all: an old cell row changes
    nothing, the site reads decide. And a finished onboarding (onboarded_area changes) rebuilds the read index at once,
    not after READS_TTL_S."""
    b = (36.6107, -115.4203)
    cell = store.cell_of(*b)
    old = (datetime.now(timezone.utc) - timedelta(days=10)).isoformat(timespec="seconds")
    added = []
    try:
        for i in range(3):
            added.append(venue(b, 100 * i, 50, f"Ledger Site {i}", website=f"https://ledger{i}.example/"))
        for t in store.TOPICS:
            con.execute("INSERT OR REPLACE INTO jobs (key, kind, status, finished_at) VALUES (?,?,?,?)",
                        (f"cell:{cell}:{t}", "cell", "done", old))
        con.commit()
        S._READS["until"] = 0.0
        cv = S.search(*b, when=on_weekday(b, 1, 17, 0), intent="happy hour near me", discover=False)["coverage"]
        assert cv["status"] == "partial" and cv["searched_at"] is None and "basis" not in cv, cv
        for i in range(3):
            con.execute("INSERT OR REPLACE INTO page_watch (url, scope, owner, outcome, checked_at) VALUES (?,?,?,?,?)",
                        (f"https://ledger{i}.example/specials", "venue", added[i], "unchanged_hash", store.now_iso()))
        con.commit()
        S._READS["until"] = 0.0
        cv = S.search(*b, when=on_weekday(b, 1, 17, 0), intent="happy hour near me", discover=False)["coverage"]
        assert cv["status"] == "fresh" and cv["basis"] == "site_reads" and cv["searched_at"] > old, cv
        assert cv["sites"]["read"] == 3 and "more than a week ago" not in (cv.get("note") or ""), cv
        # an onboarding that ends rebuilds the index without waiting out the TTL
        S._read_index()
        assert S._READS["until"] > __import__("time").monotonic()
        tile = f"{int(b[0] // 0.03)}_{int(b[1] // 0.03)}"
        con.execute("INSERT OR REPLACE INTO onboarded_area (area_key, name, status, tiles, last_run_at) VALUES (?,?,?,?,?)",
                    ("test:ledger", "Ledgerville, NV", "complete", json.dumps([tile]), store.now_iso()))
        con.commit()
        assert any(a["name"] == "Ledgerville, NV" for a in S._read_index()["areas"])
    finally:
        con.execute("DELETE FROM page_watch WHERE url LIKE 'https://ledger%.example/%'")
        con.execute("DELETE FROM jobs WHERE key LIKE ?", (f"cell:{cell}:%",))
        con.execute("DELETE FROM onboarded_area WHERE area_key='test:ledger'")
        con.commit()
        S._READS["until"] = 0.0
        _drop_area(added)


def test_empty_drinks_answers_say_the_state_rule_on_happy_hour_prices():
    """(2026-11-23, challenger round 4) The four Boston drinks empties said only "not searched": the state rule table
    (ontology.json drink_discount_law, PR #52) bars happy-hour drink prices in Massachusetts. An empty drinks or
    happy-hour answer there says so, as information with its source and not as legal advice; a state whose rule is
    an hour limit says so only outside the allowed hours (Ohio: not after 9pm); a food ask says nothing of it."""
    bos = (42.3554, -71.0605)
    r = S.search(*bos, when=on_weekday(bos, 1, 17, 0), intent="best happy hour nearby", discover=False)
    if not r["deals"]:
        assert r["say"].startswith("Massachusetts rules bar happy-hour drink prices"), r["say"]
        assert "not legal advice" in r["say"] and r["law"]["state"] == "MA" and "not legal advice" in r["law"]["note"], r
        assert r["law"]["source"].startswith("https://"), r["law"]
    r = S.search(*bos, when=on_weekday(bos, 1, 17, 0), intent="pizza deals", discover=False)
    assert "Massachusetts" not in r["say"], ("a food ask at happy-hour time says nothing of the drinks rule", r["say"])
    cmh = (39.9612, -82.9988)
    late = S.happy_hour_law_note(*cmh, datetime(2026, 12, 1, 22, 0))
    assert late and late["state"] == "OH" and "after 9pm" in late["say"], late
    assert S.happy_hour_law_note(*cmh, datetime(2026, 12, 1, 17, 0)) is None


def test_panel53_conditions_and_branch_prices_are_said_and_audiences_never_open():
    """(2026-11-23 panel baseline) A chain offer's purchase minimum from its fine print is said in the sentence; the
    hand-read branch exception gives Dave & Buster's Times Square its own $9.99; an offer whose own words restrict it
    to hospitality workers is conditional, gate or no gate (Meller's late happy hour)."""
    o = {"offer_id": "db1", "brand_key": "examplechain", "title": "From $4.99 entree with any power card",
         "terms": "Choose any power card and get an entree for $4.99.", "status": "active", "sources": "[]",
         "gates": json.dumps(["with_purchase", "min_spend"]),
         "tags": json.dumps({"limit_note": ["needs a $25+ power card purchase"], "min_spend": [25.0]})}
    raw = {**C.as_deal(o), "venue": {"name": "Example Chain", "distance_m": 200}}
    d = {"id": "db1", "title": raw["title"], "venue": raw["venue"], "chain": True, "gates": ["min_spend", "with_purchase"],
         "when": {"text": "likely on then, every day, hours not listed", "status": "on_then"}}
    one = S._one(d, raw, "America/New_York", True)
    assert "needs a $25+ power card purchase" in one and "minimum spend" not in one, one
    from dealfinder.atlas import chain_offers as CO
    db = {"brand_key": "dave and buster", "title": "$4.99 entrée with a $25+ Power Card purchase (Play & Eat combo), "
                                                     "dine-in, one per person", "price": 4.99}
    ts = {"name": "Dave & Buster's", "website": "https://www.daveandbusters.com/locations/new-york-city-times-square",
          "addr": "234 West 42nd Street", "lat": 40.7565, "lon": -73.9886, "distance_m": 228}
    row = {"deal_id": "db2", "scope": "brand", "brand_key": "dave and buster", "title": db["title"], "chain": True,
           "venue": ts, "offer": db, "items": [{"name": "entree", "price": 4.99}],
           "when": {"text": "likely on then", "status": "on_now"}, "why": {"value": 0.6}, "score": 0.5, "trust": "confirmed"}
    shaped = S._shape(row, [], {}, full=True)
    assert shaped["title"].startswith("$9.99 entrée at this branch (Times Square)") and \
        shaped["items"][0]["price"] == 9.99, shaped
    other = S._shape({**row, "venue": {**ts, "website": None, "addr": "1 Main St", "lat": 40.0, "lon": -75.0}}, [], {}, full=True)
    assert other["title"].startswith("$4.99 entrée with a $25+ Power Card purchase"), other["title"]
    assert CO.price_at_branch(db, ts)["price"] == 9.99
    hh = {"title": "Sunday-Thursday late-night happy hour 11pm-2am",
          "summary": "Late-night happy hour; let the bartender know that you work in hospitality to get a special menu."}
    assert R.condition_of(hh) == "service-industry workers only"
    assert R.condition_of({"title": "Happy hour 4-7pm", "summary": "$5 drafts at the bar"}) is None
    # (review of #56) Meller's two rows share one summary; only the late one's quote restricts it. The everyday
    # 12-7pm happy hour is for everyone: its own words (title, quote) decide, not a summary that names the other card
    summ = "Happy hour runs Monday to Friday 12pm-7pm; Hospitality workers can ask the bartender for a special happy hour menu."
    day = {"title": "Monday-Friday happy hour 12pm-7pm", "summary": summ,
           "evidence": [{"url": "https://www.mellers1702.com", "quote": "happy hour monday - friday 12pm - 7pm industry "
                         "late night happy hours late night happy hour sunday - thursday 11pm - 2am"}]}
    late = {"title": "Sunday-Thursday late-night happy hour 11pm-2am", "summary": summ,
            "evidence": [{"url": "https://www.mellers1702.com", "quote": "late night happy hour sunday - thursday 11pm - "
                          "2am let the bartender know that you work in hospitality to get a special happy hour menu"}]}
    assert R.condition_of(day) is None, R.condition_of(day)
    assert R.condition_of(late) == "service-industry workers only"


def test_review71_one_site_read_today_does_not_make_a_circle_fresh():
    """(review of #71) With "the newer of the two times wins", a circle's site reads decide more often. They said
    `fresh` from the circle's NEWEST read: one watched page read this morning made fresh a circle whose other sites
    were last read three weeks ago. The circle counts as searched as of the time by which READ_SHARE of its sites
    were read; the note still names the latest read."""
    b = (36.2107, -115.9203)
    # (2026-11-26) the screen cycle is 30 days, so the other sites count as current up to SCREEN_TTL_S (35 days): 40
    # days old is out of date under the two-part rule; with it off, #71's 7-day rule (21 days is out of date)
    weeks = (datetime.now(timezone.utc) - timedelta(days=40)).isoformat(timespec="seconds")
    added = []
    try:
        for i in range(4):
            added.append(venue(b, 100 * i, 50, f"Share Site {i}", website=f"https://share{i}.example/"))
        for i in range(4):
            con.execute("INSERT OR REPLACE INTO page_watch (url, scope, owner, outcome, checked_at) VALUES (?,?,?,?,?)",
                        (f"https://share{i}.example/hh", "venue", added[i], "unchanged_hash",
                         store.now_iso() if i == 0 else weeks))
        con.commit()
        S._READS["until"] = 0.0
        cv = S.search(*b, when=on_weekday(b, 1, 17, 0), intent="happy hour near me", discover=False)["coverage"]
        assert cv["status"] == "stale" and cv["searched_at"] == weeks and cv["basis"] == "site_reads", cv
        assert cv["sites"] == {"with_website": 4, "read": 4, "last_read": store.now_iso()[:10]}, cv
        # a second site read today: half of the four were read recently -> fresh
        con.execute("UPDATE page_watch SET checked_at=? WHERE url='https://share1.example/hh'", (store.now_iso(),))
        con.commit()
        S._READS["until"] = 0.0
        cv = S.search(*b, when=on_weekday(b, 1, 17, 0), intent="happy hour near me", discover=False)["coverage"]
        assert cv["status"] == "fresh" and cv["searched_at"] > weeks, cv
        # #71's rule (switch off): 21 days is out of date
        three = (datetime.now(timezone.utc) - timedelta(days=21)).isoformat(timespec="seconds")
        con.execute("UPDATE page_watch SET checked_at=? WHERE url != 'https://share0.example/hh' AND url LIKE "
                    "'https://share%.example/hh'", (three,))
        con.commit()
        S._READS["until"] = 0.0
        S.TWO_PART = False
        try:
            cv = S.search(*b, when=on_weekday(b, 1, 17, 0), intent="happy hour near me", discover=False)["coverage"]
        finally:
            S.TWO_PART = True
        assert cv["status"] == "stale" and cv["searched_at"] == three, cv
    finally:
        con.execute("DELETE FROM page_watch WHERE url LIKE 'https://share%.example/%'")
        for v in added:
            con.execute("DELETE FROM venues WHERE venue_id=?", (v,))
        con.commit()
        S._READS["until"] = 0.0


def test_freshness_has_two_parts_deal_pages_and_the_other_sites_screen():
    """(2026-11-26) San Diego and New York re-read their deal pages every morning, but a site with no offer is screened
    again only every 30 days, so #71's "half the sites read within 7 days" would have called them `stale` from about
    11-27 / 11-30. The label says both: when the pages behind the circle's local deals were last read (deal_pages,
    each row's page_checked) and when the other venue websites were screened for new offers (other_sites). `fresh`
    needs both current (deal pages half read within 3 days, other sites half screened within 35 days); an unscreened
    area is never fresh."""
    b = (36.9107, -115.2203)
    now = datetime.now(timezone.utc)
    ago = lambda days: (now - timedelta(days=days)).isoformat(timespec="seconds")  # noqa: E731
    added, ids = [], []
    try:
        for i in range(2):
            added.append(venue(b, 100 * i, 50, f"Deal Site {i}", website=f"https://dealsite{i}.example/"))
            ids.append(deal(added[-1], f"${5 + i} drafts happy hour", url=f"https://dealsite{i}.example/hh"))
            con.execute("INSERT OR REPLACE INTO deal_tier (deal_id, tier, reasons, features, url, page_checked, src, "
                        "rule_v, at) VALUES (?, 'confirmed', '', '{}', ?, ?, 'page', 99, ?)",
                        (ids[-1], f"https://dealsite{i}.example/hh", ago(0.1), ago(0.1)))
            con.execute("INSERT OR REPLACE INTO page_watch (url, scope, owner, outcome, checked_at) VALUES (?,?,?,?,?)",
                        (f"https://dealsite{i}.example/hh", "venue", added[-1], "unchanged_hash", ago(0.1)))
        for i in range(4):
            added.append(venue(b, 300 + 60 * i, 50, f"Quiet Site {i}", website=f"https://quietsite{i}.example/"))
            con.execute("INSERT OR REPLACE INTO page_watch (url, scope, owner, outcome, error, checked_at) VALUES "
                        "(?,?,?,?,?,?)", (f"https://quietsite{i}.example/", "venue", added[-1], "screened_none",
                                          "no_offers", ago(20)))
        con.commit()

        def cov():
            S._READS["until"] = 0.0
            return S.search(*b, when=on_weekday(b, 1, 17, 0), intent="happy hour near me", discover=False,
                            fields="full")["coverage"]
        cv = cov()
        f = cv["freshness"]
        # 6 sites, half read by 20 days ago: #71's rule said stale; the deal pages were read today, the 4 others
        # screened 20 days ago, inside the 30-day cycle: fresh
        assert cv["status"] == "fresh" and cv["searched_at"] == ago(20), cv
        assert f["deal_pages"]["deals"] == 2 and f["deal_pages"]["current"] is True, f
        assert f["other_sites"]["sites"] == 4 and f["other_sites"]["screened"] == 4 and f["other_sites"]["share"] == 1.0 \
            and f["other_sites"]["current"] is True, f
        assert "The pages behind the local deals here were last read" in cv["note"] and \
            "4 of the other 4 venue websites" in cv["note"], cv["note"]
        # (review of #74) coverage is about the place, not the words: an ask that excludes the deals here says the same
        S._READS["until"] = 0.0
        ex = S.search(*b, when=on_weekday(b, 1, 17, 0), intent="food, no bars", discover=False, fields="full")
        assert ex["coverage"]["freshness"] == f and ex["coverage"]["status"] == "fresh", (ex["coverage"], f)
        S.TWO_PART = False
        try:
            assert cov()["status"] == "stale", "#71's single rule, switch off"
        finally:
            S.TWO_PART = True
        # the deal pages not re-read for 5 days: stale, said in the note
        con.execute(f"UPDATE deal_tier SET page_checked=? WHERE deal_id IN ({','.join('?' * len(ids))})", (ago(5), *ids))
        con.commit()
        cv = cov()
        assert cv["status"] == "stale" and cv["freshness"]["deal_pages"]["current"] is False, cv
        assert "half of them not since" in cv["note"], cv["note"]
        con.execute(f"UPDATE deal_tier SET page_checked=? WHERE deal_id IN ({','.join('?' * len(ids))})", (ago(0.1), *ids))
        # the other sites screened 40 days ago: past the cycle, stale
        con.execute("UPDATE page_watch SET checked_at=? WHERE url LIKE 'https://quietsite%'", (ago(40),))
        con.commit()
        cv = cov()
        assert cv["status"] == "stale" and cv["freshness"]["other_sites"]["current"] is False, cv
        assert "out of date" in cv["note"], cv["note"]
        # only 1 of the 4 others ever screened, yesterday (3 of 6 sites read: searched, by its deal sites): the screens
        # that were made are recent, so not stale; the share says how few
        con.execute("UPDATE page_watch SET checked_at=? WHERE url LIKE 'https://quietsite%'", (ago(1),))
        con.execute("UPDATE page_watch SET error='refused' WHERE url IN ('https://quietsite1.example/', "
                    "'https://quietsite2.example/', 'https://quietsite3.example/')")
        con.commit()
        cv = cov()
        o = cv["freshness"]["other_sites"]
        assert cv["status"] == "fresh" and o["screened"] == 1 and o["share"] == 0.25 and o["half_screened_by"] is None, cv
        assert "1 of the other 4 venue websites" in cv["note"] and "half of them by" not in cv["note"], cv["note"]
        # ... and that one screen 40 days old: stale
        con.execute("UPDATE page_watch SET checked_at=? WHERE url='https://quietsite0.example/'", (ago(40),))
        con.commit()
        assert cov()["status"] == "stale"
        # under half of all sites read: partial, never fresh, no freshness block
        con.execute("UPDATE page_watch SET error='refused' WHERE url='https://quietsite0.example/'")
        con.execute("UPDATE page_watch SET outcome='screened_none', error='refused' WHERE url='https://dealsite1.example/hh'")
        con.commit()
        cv = cov()
        assert cv["status"] == "partial" and "freshness" not in cv and "1 of the 6 venue websites" in cv["note"], cv
    finally:
        con.execute("DELETE FROM page_watch WHERE url LIKE 'https://dealsite%' OR url LIKE 'https://quietsite%'")
        con.commit()
        S._READS["until"] = 0.0
        _drop_area(added, ids)


def test_third_party_local_rows_are_not_served():
    """(2026-11-27, owner's decision) The "$4 pints" row rests only on a blog (trust reported, an editorial source):
    with the rule on it is not served at all, and with the rule off it is served, labelled, as before."""
    r = S.search(*SD, when="2026-11-17T17:00:00", radius_m=1600, limit=25, _now="2026-11-17T17:00:00")
    ids = {x.get("id") for x in (r.get("deals") or []) + (r.get("also") or []) + (r.get("alternatives") or [])}
    assert IDS["reported"] not in ids and ids, "a third-party-only local row is not served"
    off = _third_party_local_off(lambda: S.search(*SD, when="2026-11-17T17:00:00", radius_m=1600, limit=25,
                                                  _now="2026-11-17T17:00:00"))()
    assert IDS["reported"] in {x.get("id") for x in (off.get("deals") or []) + (off.get("also") or [])}, \
        "with ATLAS_THIRD_PARTY_LOCAL=0 it is served as before"


def test_warm_fills_caches_writes_nothing_and_changes_no_answer():
    """(perf, 2026-12-09) serve.main warms the process's caches before the first ask (search.warm) and rebuilds the
    site-read and host indexes before they expire (search.refresh_indexes). Neither writes to the store, and the
    answers after warming are the answers before it."""
    import time as _time
    before = S.search(*SD, when=local(SD, 17), limit=25, fields="full")
    S.flush_writes()
    con = store.connect()
    n_req = con.execute("SELECT count(*) FROM requests").fetchone()[0]
    n_seen = con.execute("SELECT count(*) FROM seen").fetchone()[0]
    asked, real = [], S.search

    def ask(*a, **k):
        first = k.get("radius_m") == S.WARM_METRO_M and not any(q.get("radius_m") == S.WARM_METRO_M for _, q in asked)
        asked.append((a, k))
        if first:
            raise RuntimeError("database is locked")     # a metro that fails is skipped, the others are asked
        return real(*a, **k)
    S.search = ask
    from dealfinder import safety
    safety._JUDGED.clear()
    try:
        r = S.warm()
    finally:
        S.search = real
    assert r["cells"] >= 1 and r["rows"] >= 1, r
    # (2026-12-22) last the metros we lead with, the first of them at the very end: the rows read last are the ones kept
    from dealfinder import citypages, public
    from dealfinder.atlas import places
    slug = lambda n: "/nyc" if n == "New York, NY" else f"/{n[-2:]}/{n[:-4]}".lower().replace(" ", "-")  # noqa: E731
    assert tuple(map(slug, S.WARM_METROS)) == citypages.BIG and S.WARM_METRO_M >= public.RADIUS_LADDER_MI[-1] * public.MILE_M - 1
    last = asked[-len(S.WARM_METROS):]
    want = [places.read(n)["place"] for n in reversed(S.WARM_METROS)]
    assert [a for a, _ in last] == [(p["lat"], p["lon"]) for p in want] and all(k["_probe"] for _, k in last)
    S.flush_writes()
    assert con.execute("SELECT count(*) FROM requests").fetchone()[0] == n_req, "a warm-up is not a request"
    assert con.execute("SELECT count(*) FROM seen").fetchone()[0] == n_seen
    judged = len(safety._JUDGED)
    after = S.search(*SD, when=local(SD, 17), limit=25, fields="full")
    assert judged and len(safety._JUDGED) == judged, "a visitor's ask judged texts the warm-up had not"
    strip = lambda a: json.dumps({k: v for k, v in a.items() if k not in ("debug", "took_ms")}, sort_keys=True, default=str)  # noqa: E731
    assert strip(before) == strip(after)
    # refresh: an index about to expire is rebuilt with a new expiry; readers are never left without one
    from dealfinder.atlas import venue_state as VS
    S._read_index(); VS.host_index()
    S._READS["until"] = VS._IDX["until"] = _time.monotonic() + 1
    S.refresh_indexes()
    assert S._READS["until"] > _time.monotonic() + S.READS_TTL_S - 5
    assert VS._IDX["until"] > _time.monotonic() + VS.INDEX_TTL_S - 5
    old = os.environ.get("ATLAS_WARM")
    os.environ["ATLAS_WARM"] = "0"
    try:
        assert S.start_warm() is None
    finally:
        os.environ.pop("ATLAS_WARM") if old is None else os.environ.__setitem__("ATLAS_WARM", old)


def test_an_outing_word_is_not_read_as_an_unknown_venue_name():
    # (2026-12-21) "nightlife deals" was answered "No venue called 'nightlife deals' is known near here"
    from datetime import datetime
    from dealfinder.atlas import intent as I, search as S
    def name(q):
        return S.unknown_venue(q, I.parse(q, datetime(2026, 12, 21, 18)))
    for q in ("nightlife deals", "clubs", "birthday deals", "football specials", "rooftop", "outdoor seating", "Nightlife deals",
              "weekday food specials", "weekend specials"):      # (2026-12-22) answered with no deal
        assert name(q) is None, q
    for q in ("Cafe Sevilla", "Nightlife Lounge", "OTB", "the independent"):
        assert name(q) == q, q


def test_another_days_deals_fill_a_short_page_only():
    """(2026-12-22) beside deals that are on, another day's come as `alternatives` where the page has room; a full page
    has none (they made every answer about 700 characters longer), and the next page still lists them."""
    b = (36.9105, -115.2406)
    ids = [venue(b, 90 * i, 0, f"Wing Room {i}", website=f"https://wingroom{i}.example/") for i in range(1, 9)]
    for i, v in enumerate(ids):
        deal(v, f"$6 wings at room {i}", dayparts=("dinner",), cats=("food",), tag_items=("wing",), deal_type="special",
             items=[{"name": "wings", "price": 6}], start="16:00", end="21:00", days=[1] if i < 5 else [3])
    con.commit()
    ask = lambda n: S.search(*b, when=on_weekday(b, 1, 18, 0), intent="wings", limit=n, discover=False)  # noqa: E731
    full, short = ask(5), ask(10)
    assert len(full["deals"]) == 5 and not full.get("alternatives"), (titles(full), full.get("alternatives"))
    alts = short.get("alternatives") or []
    assert len(short["deals"]) == 5 and alts and all(a["alt"] == "next_on" for a in alts), (titles(short), alts)


def test_a_page_filled_with_chain_deals_has_no_other_day_or_times_vary_alternatives():
    """(2026-12-22) the chain deals that top up a happy-hour page count as its rows: a full page carries no `next_on`
    and no `times_vary` alternatives, a short one does."""
    b, vs, ds = (36.4105, -115.7406), [], []
    vary = [{"days": None, "days_basis": "daily", "start_time": None, "end_time": None, "hours_basis": "unstated"}]
    try:
        for i, (bk, name, title) in enumerate([("mcd", "McDonald's", "$5 Meal Deal"), ("wen", "Wendy's", "Free fries with any purchase"),
                                               ("dom", "Domino's", "Half off any pizza"), ("chilis", "Chili's", "")]):
            vs.append(venue(b, 100 + 60 * i, 40, name, brand=bk, oh="24/7"))
            con.execute("INSERT OR REPLACE INTO brands (brand_key, name, n_venues) VALUES (?,?,1)", (bk, name))
            if title:
                ds.append(deal(None, title, scope="brand", brand=bk, start=None, end=None, dayparts=(), cats=("food",), deal_type="special"))
        _hh_offer("chilis", "t-hh-chilis", "Happy hour: $3 select beers, $7 tequila classic margarita",
                  [{"name": "16 oz. bud light", "price": 3.0}, {"name": "tequila classic margarita", "price": 7.0}], vary, "times vary by location")
        for i, day in enumerate((1, 3)):
            vs.append(venue(b, 200, 90 * i, f"Fill Room {i}", website=f"https://fillroom{i}.example/"))
            ds.append(deal(vs[-1], f"Happy hour: ${5 + i} drafts and $3 tacos", cats=("drinks", "food"), days=[day]))
        con.commit()
        ask = lambda n: S.search(*b, when=on_weekday(b, 1, 17, 0), intent="happy hour", limit=n, discover=False)  # noqa: E731
        kinds = lambda r: {a["alt"] for a in r.get("alternatives") or []}  # noqa: E731
        full, short = ask(4), ask(10)
        assert len(full["deals"]) == 4 and not kinds(full) & {"next_on", "times_vary"}, (titles(full), kinds(full))
        assert len(short["deals"]) == 4 and kinds(short) >= {"next_on", "times_vary"}, (titles(short), kinds(short))
        after = S.search(*b, when=on_weekday(b, 1, 17, 0), intent="happy hour", limit=10, discover=False, exclude=[d["id"] for d in full["deals"]])
        assert {"Fill Room 1", "Chili's"} <= {d["venue"]["name"] for d in after["deals"]} and full.get("next"), (titles(after), full.get("next"))
    finally:
        con.execute("DELETE FROM chain_offer WHERE offer_id LIKE 't-hh-%'")
        for v in vs:
            con.execute("DELETE FROM venues WHERE venue_id=?", (v,))
        for d in ds:
            con.execute("DELETE FROM deals WHERE deal_id=?", (d,))
        con.commit()


def test_the_row_shown_names_the_food():
    """(2026-12-27) a title that leaves the food out names it first, from the stored item: the asked dish, or any food
    under a drinks-only title; never for a drinks ask, only an item with its own positive price."""
    row = lambda title, items, **d: ({"title": title, "venue": {"name": "Bar"}, **d.pop("row", {})},  # noqa: E731
                                     {"items": items, **d})

    def said(title, items, drinks_ask=False, **d):
        r, raw = row(title, items, **d)
        S.food_first(r, raw, drinks_ask)
        return r["title"]

    drafts = [{"name": "drafts", "price": 6}, {"name": "bites", "price": 5}]
    assert said("$6 drafts, $7 wines", drafts) == "$5 bites (part of: $6 drafts, $7 wines)"
    for item in ({"name": "half-priced apps"}, {"name": "taco", "price": 0}):            # no price of its own
        assert said("$6 drafts", [item]) == "$6 drafts"
        assert said("$6 drafts", [], row={"matched_item": item}) == "$6 drafts"
    assert said("$4 lagers", [{"name": "lagers", "price": 4}, {"name": "fry basket"}, {"name": "empanadas", "price": 8}]) \
        == "$8 empanadas (part of: $4 lagers)"
    assert said("$6 drafts", drafts, drinks_ask=True) == "$6 drafts"
    assert said("$6 drafts", [{"name": "empanadas (beef, chicken, spinach &", "price": 4}]) \
        == "$4 empanadas (part of: $6 drafts)"
    for title, items in (("$5 wings and drafts", [{"name": "nachos", "price": 9}]),      # the title names food
                         ("Happy hour", [{"name": "nachos", "price": 9}]),              # ... or no drink either
                         ("$6 drafts", [{"name": "chocolate martini", "price": 9}])):   # no item that is only food
        assert said(title, items) == title
    pizza = {"matched_item": {"name": "personal pizza", "price": 7}}
    assert said("$5 apps and beers", [], row=pizza) == "$7 personal pizza (part of: $5 apps and beers)"
    assert said("$7 pizza and beers", [], row=pizza) == "$7 pizza and beers"
    v = venue((33.4, -111.9), 100, 0, "Food Named Tap")
    did = deal(v, "$4 drafts", cats=("food", "drinks"), items=[{"name": "drafts", "price": 4}, {"name": "nachos", "price": 8}])
    try:
        for ask in ("happy hour", "nachos"):
            r = S.search(33.4, -111.9, when=local((33.4, -111.9), 17), intent=ask)
            assert titles(r) == ["$8 nachos (part of: $4 drafts)"], (ask, titles(r))
        assert r["say"].count("(part of:") == 1, r["say"]                  # `say` is not told twice
    finally:
        con.execute("DELETE FROM deals WHERE deal_id=?", (did,))
        con.execute("DELETE FROM venues WHERE venue_id=?", (v,))
        con.commit()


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
    print(f"{len(tests) - failed}/{len(tests)} passed" + (f"  (10 deals = {globals().get('SIZE_10')} bytes)" if "SIZE_10" in globals() else ""))
    sys.exit(1 if failed else 0)
