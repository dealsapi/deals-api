"""NYC neighbourhood pages (dealfinder/geopages.py): offline, a tiny in-memory store, no network.

    python3 tests/test_geopages.py
"""
import _nomodel  # noqa: F401  first: no test reaches a model (tests/_nomodel.py)
import json
import os
import re
import sqlite3
import sys
import tempfile
from datetime import date, datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from dealfinder import devsite as D  # noqa: E402
from dealfinder import geopages as G  # noqa: E402
from dealfinder import tools as T  # noqa: E402

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
NOW = datetime(2026, 12, 15, 11, 5, tzinfo=timezone.utc)          # 06:05 New York time, a Tuesday


def _square(lat, lon, d=0.01):
    return [[lon - d, lat - d], [lon + d, lat - d], [lon + d, lat + d], [lon - d, lat + d], [lon - d, lat - d]]


def _areas():
    """Two halves of one neighbourhood ('Testville (North)' and '(South)': one page), and a thin area."""
    raw = [{"code": "MN01", "name": "Testville (North)", "borough": "Manhattan", "type": 0,
            "rings": [_square(40.73, -73.98)]},
           {"code": "MN02", "name": "Testville (South)", "borough": "Manhattan", "type": 0,
            "rings": [_square(40.71, -73.98)]},
           {"code": "BK01", "name": "Quiet Hook-Little Pier", "borough": "Brooklyn", "type": 0,
            "rings": [_square(40.66, -73.95)]}]
    p = os.path.join(tempfile.mkdtemp(), "nta.json")
    with open(p, "w") as f:
        json.dump({"areas": raw}, f)
    return G.load_areas(p)


def _store():
    con = sqlite3.connect(":memory:")
    con.executescript("""
    CREATE TABLE venues (venue_id TEXT PRIMARY KEY, name TEXT, lat REAL, lon REAL, addr TEXT, amenity TEXT, website TEXT);
    CREATE TABLE deals (deal_id TEXT PRIMARY KEY, scope TEXT, venue_id TEXT, title TEXT, summary TEXT, items TEXT,
      deal_type TEXT, days TEXT, start_time TEXT, end_time TEXT, valid_from TEXT, valid_to TEXT, channel TEXT,
      price REAL, savings_abs REAL, savings_pct REAL, status TEXT, last_checked TEXT);
    CREATE TABLE evidence (deal_id TEXT, url TEXT, kind TEXT, page_confirmed INTEGER, checked_at TEXT);
    CREATE TABLE deal_condition (deal_id TEXT, ord INTEGER, kind TEXT, text TEXT);
    CREATE TABLE requests (id INTEGER, lat REAL, lon REAL);
    CREATE TABLE demand_cell (cell TEXT, n INTEGER);
    """)
    served = {}

    def venue(vid, name, lat, lon, amenity="bar", addr="1 Test St"):
        con.execute("INSERT INTO venues VALUES (?,?,?,?,?,?,?)", (vid, name, lat, lon, addr, amenity, f"https://{vid}.example"))

    def deal(did, vid, title, *, dtype="happy_hour", days=None, start="16:00", end="19:00", channel="in_store",
             price=7.0, serve=True, kind="venue_site", status="active", url=None):
        con.execute("INSERT INTO deals VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (did, "venue", vid, title, title, json.dumps([{"name": "beer", "price": price}]), dtype,
                     json.dumps(days) if days is not None else None, start, end, None, None, channel, price, None,
                     None, status, "2026-12-15T03:00:00+00:00"))
        con.execute("INSERT INTO evidence VALUES (?,?,?,?,?)", (did, url or f"https://{vid}.example/happy-hour", kind, 1,
                                                                 "2026-12-15T03:00:00+00:00"))
        served[did] = {"served": serve}

    for i in range(3):                                   # Testville North: three bars
        venue(f"n{i}", f"North Bar {i}", 40.73 + i * 0.001, -73.98)
        deal(f"dn{i}", f"n{i}", f"$7 drafts at North Bar {i}", days=[0, 1, 2, 3, 4])
    venue("s0", "South <Pub>", 40.71, -73.98, amenity="pub")          # Testville South: same page
    deal("ds0", "s0", "Late-night $5 shots", start="22:00", end="01:00", price=5.0)
    deal("ds1", "s0", "Half-price wings on Sunday", dtype="percent_off", days=[6], start=None, end=None, price=None)
    con.execute("INSERT INTO deal_condition VALUES ('ds1', 0, 'dine_in_only', 'Dine-in only')")
    deal("held", "s0", "Held row", serve=False)                       # not served: never listed
    deal("web", "s0", "Online-only coupon", channel="online")         # off premises: not listed
    deal("third", "s0", "Only on a blog", kind="editorial")           # no venue page: not listed
    deal("gone", "s0", "Expired row", status="expired")
    venue("dup", "North Bar Zero", 40.73, -73.98, addr=None)          # the map's second record of North Bar 0
    deal("ddup", "dup", "$7 drafts at North Bar 0", days=[0, 1, 2, 3, 4], url="https://n0.example/happy-hour")
    venue("b0", "Pier Tavern", 40.66, -73.95)                         # Brooklyn: thin area, borough page only
    deal("db0", "b0", "Happy hour $6 wine", days=[5, 6])
    venue("nj", "Over The River", 40.7178, -74.0431)                  # Jersey City: not in any NTA
    deal("dnj", "nj", "Happy hour in NJ")
    con.commit()
    return con, served


def _model(monkey_min=2):
    con, served = _store()
    G.MIN_VENUES, G.FLOOR = monkey_min, 0
    return G.collect(con, NOW, _areas(), serving=served)


def _site(m):
    out = tempfile.mkdtemp()
    inp = {"tools": T.tools_json(True, D.API), "openapi": {"openapi": "3.1.0", "paths": {}},
           "example": {"say": "x", "deals": []}, "built": "2026-12-15 11:05 UTC",
           "coverage": {"at": "2026-12-15T10:00:00+00:00", "areas_onboarded": 1,
                        "national": {"venues": 1, "map_pct_of_us": 1, "us_venues_est": 1, "with_site": 1, "screened": 1,
                                     "independent_with_site": 1, "screened_pct": 1, "with_deals": 1,
                                     "deals_read_7d_pct": 1}, "areas": []}}
    inp.update(G.geo_inputs(m))
    D.write_pages(out, inp)
    return out


def _read(out, name):
    with open(os.path.join(out, name)) as f:
        return f.read()


def test_formatting():
    assert G.days_text(None) == "Every day" and G.days_text(list(range(7))) == "Every day"
    assert G.days_text([0, 1, 2, 3, 4]) == "Mon–Fri" and G.days_text([5, 6]) == "Sat, Sun"
    assert G.days_text([0, 2, 3, 4]) == "Mon, Wed–Fri"
    assert G.hours_text("16:00", "19:00") == "4 pm–7 pm" and G.hours_text("22:30", "01:30") == "10:30 pm–1:30 am"
    assert G.hours_text("12:00", "00:00") == "noon–midnight" and G.hours_text(None, None) == "During opening hours"
    assert G.hours_text(None, "19:00") == "until 7 pm"
    assert G.price_text({"items": [{"price": 6}, {"price": 12}]}) == "$6–$12"
    assert G.price_text({"items": [], "price": 0, "deal_type": "free_item"}) == "Free"
    assert G.price_text({"items": [], "savings_pct": 50}) == "50% off"
    assert G.display_name("Midtown South-Flatiron-Union Square") == "Midtown South, Flatiron and Union Square"
    assert G.display_name("Bedford-Stuyvesant") == "Bedford-Stuyvesant"
    assert G.slug("Hell's Kitchen") == "hells-kitchen"
    assert G.on_day({"days": [1]}, date(2026, 12, 15)) and not G.on_day({"days": [0]}, date(2026, 12, 15))
    assert not G.on_day({"days": None, "valid_to": "2026-12-14"}, date(2026, 12, 15))


def test_only_served_on_premises_rows_with_the_venues_own_page():
    m = _model()
    ids = {d["deal_id"] for p in m["pages"].values() for d in p["deals"]} | {d["deal_id"] for v in m["thin"].values() for d in v}
    assert {"held", "web", "third", "gone", "dnj"}.isdisjoint(ids), ids
    assert {"dn1", "dn2", "ds0", "ds1", "db0"} <= ids
    assert len(ids & {"dn0", "ddup"}) == 1                  # one venue twice on the map: its deal listed once
    assert "dn0" in ids                                     # the record with an address wins


def test_parts_share_a_page_and_thin_areas_go_to_the_borough():
    m = _model()
    assert set(m["pages"]) == {"testville"}, m["pages"].keys()
    p = m["pages"]["testville"]
    assert p["borough"] == "Manhattan" and p["venues"] == 4 and len(p["ntas"]) == 2
    assert [d["deal_id"] for d in m["thin"]["Brooklyn"]] == ["db0"]
    m3 = _model(monkey_min=5)                               # below the bar: no neighbourhood page at all
    assert m3["pages"] == {} and len(m3["thin"]["Manhattan"]) == 5


def test_floor_refuses_a_thin_store():
    con, served = _store()
    G.MIN_VENUES, G.FLOOR = 2, 1000
    try:
        G.collect(con, NOW, _areas(), serving=served)
    except RuntimeError as ex:
        assert "floor" in str(ex)
    else:
        raise AssertionError("a store with too few rows must stop the build")
    finally:
        G.FLOOR = 0


def test_reads_no_request_or_demand_data():
    con, served = _store()
    sql = []
    con.set_trace_callback(sql.append)
    G.MIN_VENUES, G.FLOOR = 2, 0
    G.collect(con, NOW, _areas(), serving=served)
    text = " ".join(sql).lower()
    for t in ("requests", "demand", "seen", "outcome_log", "market"):
        assert not re.search(rf"\b{t}\b", text), t


def test_pages_are_written_linked_and_listed():
    m = _model()
    out = _site(m)
    for name in ("nyc.html", "nyc/manhattan.html", "nyc/brooklyn.html", "nyc/testville.html"):
        assert os.path.getsize(os.path.join(out, name)) > 0, name
    assert not os.path.exists(os.path.join(out, "nyc", "quiet-hook-little-pier.html"))   # no doorway page
    sm = _read(out, "sitemap.xml")
    for p in ("/nyc", "/nyc/manhattan", "/nyc/brooklyn", "/nyc/testville", "/quickstart"):
        assert f"<loc>{D.SITE}{p}</loc>" in sm, p
    llms = _read(out, "llms.txt")
    assert "## NYC happy hours" in llms and f"{D.SITE}/nyc/testville" in llms
    assert llms.index("## NYC happy hours") < llms.index("## Optional")
    full = _read(out, "llms-full.txt")
    assert f"<!-- {D.SITE}/nyc -->" in full and f"<!-- {D.SITE}/nyc/manhattan -->" in full
    assert f"<!-- {D.SITE}/nyc/testville -->" not in full  # neighbourhood pages: listed in llms.txt, not copied
    for name in ("index.html", "coverage.html"):
        page = _read(out, name)
        assert 'href="/nyc"' in page and 'href="/nyc/testville"' in page, name


def test_area_page_content():
    m = _model()
    page = _read(_site(m), "nyc/testville.html")
    assert "<h1>Happy hours and specials in Testville, Manhattan</h1>" in page
    assert '<link rel="canonical" href="https://dealsapi.dev/nyc/testville">' in page
    assert re.search(r'As of <time datetime="2026-12-15T06:05-05:00">Tuesday, December 15, 2026, 6:05 AM', page)
    for must in ("North Bar 1", "$7 drafts at North Bar 1", "Mon–Fri", "4 pm–7 pm", "2026-12-15",
                 'href="https://n1.example/happy-hour"', "Dine-in only", "on today", D.MCP_URL, 'href="/quickstart"',
                 "/v2/deals?lat=", "For AI assistants", "21 or older", "drink responsibly", "not an endorsement", "Last checked"):
        assert must in page, must
    assert "South &lt;Pub&gt;" in page and "South <Pub>" not in page       # venue text is escaped
    assert "Pier Tavern" not in page                                       # another area's deal
    assert "Held row" not in page and "Online-only" not in page


def test_structured_data_is_valid_and_honest():
    m = _model()
    out = _site(m)
    for name in ("nyc.html", "nyc/manhattan.html", "nyc/testville.html"):
        page = _read(out, name)
        scripts = re.findall(r"<script([^>]*)>(.*?)</script>", page, re.S)
        code = [a for a, _ in scripts if 'type="application/ld+json"' not in a]
        # the map page loads one module from this origin; every other page runs no script at all
        assert code == ([' type="module" src="/assets/map.js"'] if name == "nyc.html" else []), (name, code)
        scripts = [(a, b) for a, b in scripts if 'type="application/ld+json"' in a]
        assert scripts, name
        docs = [json.loads(b) for _, b in scripts]
        types = {x["@type"] for x in docs}
        assert {"CollectionPage", "BreadcrumbList", "FAQPage"} <= types, (name, types)
        blob = json.dumps(docs)
        for bad in ("aggregateRating", "review", "Rating", "award", "sponsor"):
            assert bad not in blob, (name, bad)
        assert "style=" not in page and "<style" not in page
    docs = [json.loads(b) for b in re.findall(r"<script[^>]*>(.*?)</script>", _read(out, "nyc/testville.html"), re.S)]
    coll = next(x for x in docs if x["@type"] == "CollectionPage")
    items = [li["item"] for li in coll["mainEntity"]["itemListElement"]]
    by = {i["name"]: i for i in items}
    assert by["South <Pub>"]["@type"] == "BarOrPub" and by["North Bar 1"]["@type"] == "BarOrPub"
    offers = by["North Bar 1"]["makesOffer"]
    assert offers[0]["url"] == "https://n1.example/happy-hour" and offers[0]["price"] == "7.00"
    assert offers[0]["priceCurrency"] == "USD" and "Mon–Fri" in offers[0]["description"]
    wings = next(o for o in by["South <Pub>"]["makesOffer"] if "wings" in o["name"])
    assert "price" not in wings                             # no single price stated: none claimed
    crumbs = next(x for x in docs if x["@type"] == "BreadcrumbList")["itemListElement"]
    assert [c["item"] for c in crumbs] == [D.SITE + "/", D.SITE + "/nyc", D.SITE + "/nyc/manhattan", D.SITE + "/nyc/testville"]
    faq = next(x for x in docs if x["@type"] == "FAQPage")
    qs = [q["name"] for q in faq["mainEntity"]]
    assert "What time is happy hour in Testville?" in qs and "Do I need to be 21?" in qs
    page = _read(out, "nyc/testville.html")
    for q in faq["mainEntity"]:                              # the FAQ markup says what the page shows
        assert D.e(q["acceptedAnswer"]["text"]) in page, q["name"]


def test_hub_lists_todays_happy_hours():
    m = _model()
    page = _read(_site(m), "nyc.html")
    assert '<h1 id=ptitle>NYC happy hours <span class=sub>Tuesday, December 15, 2026</span></h1>' in page
    assert "Happy hours on today, Tuesday, by neighbourhood" in page
    assert "$7 drafts at North Bar 1" in page               # Mon-Fri: on today
    assert "Half-price wings" not in page                    # Sunday, and not a happy hour
    assert 'href="/nyc/testville"' in page and 'href="/nyc/brooklyn#elsewhere"' in page


# ---- the map (/nyc) ---------------------------------------------------------------------------------------------

DEAL_KEYS = {"t", "k", "d", "s", "e", "p", "pt", "h", "u", "ck", "c", "vf", "vt"}
TOP_KEYS = {"v", "as_of", "tz", "boroughs", "areas", "venues", "counts", "note", "source"}


def test_map_data_shape_and_only_venue_facts():
    m = _model()
    files = G.map_files(m)
    assert set(files) == {"nyc/deals.json", "nyc/areas.json", "nyc/landmarks.json"}
    d = json.loads(files["nyc/deals.json"])
    assert set(d) == TOP_KEYS and d["v"] == G.MAP_DATA_VERSION and d["as_of"] == "2026-12-15T06:05-05:00"
    assert d["boroughs"] == list(G.BOROUGHS) and d["counts"] == {"deals": 6, "venues": 5}
    names = [v[0] for v in d["venues"]]
    assert names == sorted(names, key=str.lower) and "North Bar Zero" not in names       # deduped, alphabetical
    for name, lat, lon, addr, area, deals in d["venues"]:
        assert isinstance(lat, float) and isinstance(lon, float) and 0 <= area < len(d["areas"])
        for x in deals:
            assert set(x) <= DEAL_KEYS and {"t", "k", "d", "s", "e", "p", "pt", "h", "u", "ck"} <= set(x), x
            assert 1 <= x["d"] <= 127 and x["u"].startswith("https://") and set(x["k"]) <= {"hh", "food", "drink"}
    by = {v[0]: v for v in d["venues"]}
    drafts = by["North Bar 1"][5][0]
    assert drafts["d"] == 0b0011111 and drafts["s"] == "16:00" and drafts["p"] == 7 and drafts["k"] == ["hh", "drink"]
    assert drafts["h"] == "Mon–Fri, 4 pm–7 pm" and drafts["u"] == "https://n1.example/happy-hour"
    wings = next(x for x in by["South <Pub>"][5] if "wings" in x["t"])
    assert wings["d"] == 64 and wings["c"] == "Dine-in only" and wings["p"] is None and "food" in wings["k"]
    assert d["areas"][by["North Bar 1"][4]] == ["Testville", 0, "testville"]
    assert d["areas"][by["Pier Tavern"][4]] == ["Quiet Hook and Little Pier", 1, ""]      # a thin area: no page
    blob = files["nyc/deals.json"].decode()
    for gone in ("Held row", "Online-only", "Only on a blog", "Expired row", "Over The River"):
        assert gone not in blob, gone


def test_map_data_holds_no_request_or_demand_data():
    """Only venue deal facts: no request, demand, seen-list, market or outcome data, and no ids of anything."""
    con, served = _store()
    con.execute("INSERT INTO requests VALUES (1, 40.7123987, -73.9876543)")
    con.execute("INSERT INTO demand_cell VALUES ('40.73,-73.98', 99)")
    sql = []
    con.set_trace_callback(sql.append)
    G.MIN_VENUES, G.FLOOR = 2, 0
    m = G.collect(con, NOW, _areas(), serving=served)
    files = G.map_files(m)
    text = " ".join(sql).lower()
    for t in ("requests", "demand", "seen", "outcome_log", "market"):
        assert not re.search(rf"\b{t}\b", text), t
    blob = b"".join(files.values()).decode().lower()
    for bad in ("request", "demand", "client", "seen", "40.71239", "-73.98765", "deal_id", "venue_id", '"dn1"', '"n1"', "market"):
        assert bad not in blob, bad


def test_map_data_size_is_capped():
    m = _model()
    assert len(G.map_files(m)["nyc/deals.json"]) < 10_000
    G.MAP_MAX_BYTES, cap = 100, G.MAP_MAX_BYTES
    try:
        G.map_files(m)
    except RuntimeError as ex:
        assert "split it per borough" in str(ex)
    else:
        raise AssertionError("an oversized deals.json must stop the build")
    finally:
        G.MAP_MAX_BYTES = cap


def test_real_neighbourhood_outlines_and_landmarks_are_small_and_valid():
    areas = json.loads(G.map_files(_model())["nyc/areas.json"])
    assert len(areas["features"]) > 250 and "City Planning" in areas["attribution"]
    pts = sum(len(r[0]) for f in areas["features"] for r in f["geometry"]["coordinates"])
    assert pts < 15_000, pts                                   # simplified from ~21,800 points in the seed
    for f in areas["features"]:
        assert set(f["properties"]) == {"n", "b", "g"} and f["properties"]["b"] in G.BOROUGHS
        for poly in f["geometry"]["coordinates"]:
            assert poly[0][0] == poly[0][-1] and len(poly[0]) >= 4
    lm = G.landmarks()
    assert "Wikidata" in lm["attribution"]
    names = {x["name"] for x in lm["landmarks"]}
    for must in ("Empire State Building", "Chrysler Building", "One World Trade Center", "Statue of Liberty",
                 "Brooklyn Bridge", "Central Park", "Times Square", "Rockefeller Center", "Flatiron Building",
                 "Grand Central Terminal", "Barclays Center", "Yankee Stadium", "Citi Field", "Coney Island", "Unisphere"):
        assert must in names, must
    for x in lm["landmarks"]:
        assert re.match(r"^Q\d+$", x["qid"]) and 40.49 < x["lat"] < 40.92 and -74.26 < x["lon"] < -73.69, x["name"]


def test_kinds_and_prices():
    assert G.kinds({"title": "Happy hour", "deal_type": "happy_hour"}) == ["hh", "drink"]
    assert G.kinds({"title": "$1 oysters and $6 drafts", "deal_type": "happy_hour"}) == ["hh", "food", "drink"]
    assert G.kinds({"title": "Half-price wings", "deal_type": "percent_off"}) == ["food"]
    assert G.price_text({"items": [], "savings_pct": 0.15}) == "15% off"         # some rows store a fraction
    assert G.price_text({"items": [], "price": 5.5}) == "$5.50" and G._min_price({"items": [{"price": 4}], "price": 6}) == 4
    assert G._days_mask(None) == 127 and G._days_mask([0, 6]) == 65


def test_map_page_has_a_no_script_fallback():
    """Without script (or for a crawler): the heading, the as-of time, borough links, the happy hours on today with
    links to the venues' pages, the FAQ and the 21+ line, none of it inside a hidden element; the map's own controls
    are hidden until /assets/map.js runs."""
    m = _model()
    page = _read(_site(m), "nyc.html")
    assert '<body class="mapped">' in page and '<script type="module" src="/assets/map.js"></script>' in page
    assert '<link rel="preload" href="/nyc/deals.json" as="fetch" crossorigin>' in page
    assert "<input type=checkbox id=k-hh value=hh checked>" in page          # a happy-hour page opens on happy hours
    assert "<input type=radio name=when id=w-now value=now checked>" in page
    for el in ("map", "filters", "grab", "count", "list"):
        assert re.search(rf'id={el}\b[^>]*\bhidden\b', page), el                # shown by the script only
    fallback = page.split("<section class=fallback")[1]
    for must in ('href="/nyc/manhattan"', 'href="/nyc/brooklyn"', 'href="/nyc/testville"', "$7 drafts at North Bar 1",
                 'href="https://n1.example/happy-hour"', "<h2 id=faq>Questions</h2>", "21 or older"):
        assert must in fallback, must
    assert "hidden" not in fallback.split(">")[0]
    head = page.split("<section class=fallback")[0]
    assert "As of <time" in head and "drink responsibly" in head and 'href="/quickstart"' in head
    assert "OpenFreeMap" in head and "openstreetmap.org/copyright" in head and "Wikidata" in head


def test_static_pages_link_into_the_map():
    m = _model()
    out = _site(m)
    assert 'href="/nyc?n=testville"' in _read(out, "nyc/testville.html")
    assert 'href="/nyc?b=brooklyn"' in _read(out, "nyc/brooklyn.html")
    for name in ("nyc/deals.json", "nyc/areas.json", "nyc/landmarks.json", "assets/map.js"):
        assert os.path.getsize(os.path.join(out, name)) > 0, name
    assert '<script' not in _read(out, "nyc/testville.html").replace('<script type="application/ld+json">', "")


def test_map_script_keeps_the_position_in_the_browser():
    with open(os.path.join(REPO, "site", "assets", "map.js")) as f:
        js = f.read()
    assert "navigator.geolocation.getCurrentPosition" in js
    for bad in ("localStorage", "sessionStorage", "document.cookie", "sendBeacon", "XMLHttpRequest", "watchPosition"):
        assert bad not in js, bad
    fetches = re.findall(r'fetch\(([^)]*)\)', js)
    assert sorted(fetches) == ['"/nyc/areas.json"', '"/nyc/deals.json"', '"/nyc/landmarks.json"', "STYLE_URL"], fetches
    assert 'const STYLE_URL = "https://tiles.openfreemap.org/styles/dark"' in js
    assert "prefers-reduced-motion" in js and "weakGPU" in js and "setThreeD(false)" in js
    assert "function rankKey" in js and "TIER_MI" in js                    # tiered order, not alphabetical


def _js_functions(js: str, names: list[str]) -> str:
    """The source of top-level functions and consts of site/assets/map.js, to run them alone in node."""
    out = []
    for n in names:
        m = (re.search(rf"^(?:function {n}\(.*}}|const {n} = .*)$", js, re.M)        # one line
             or re.search(rf"^function {n}\(.*?^}}$", js, re.S | re.M))            # a block ending in "}"
        assert m, n
        out.append(m.group(0))
    return "\n".join(out)


def test_map_order_puts_happy_hours_on_now_first_and_last_call_below_them():
    """Coordinator review 2026-12-15: no position -> happy hours on now (ending soonest; a stated, lower price first),
    then those ending within 15 minutes ("last call"), then later today, then other specials on now, all-day last."""
    import shutil
    import subprocess
    with open(os.path.join(REPO, "site", "assets", "map.js")) as f:
        js = f.read()
    assert 'class="badge last">Last call' in js and "const LAST_CALL = 15;" in js
    node = shutil.which("node")
    if not node:
        print("  (node not installed: order checked statically only)")
        return
    src = _js_functions(js, ["mins", "minsLeft", "LAST_CALL", "rankKey", "cmpKey"])
    harness = src + """
const S = { when: "now" };
const now = { dow: 1, min: 16 * 60 + 50, date: "2026-12-15" };          // Tuesday 4:50 pm
const D = [
  ["allday", { s: "", e: "", k: ["food"], p: 4 }, 3],
  ["hh-ends-5", { s: "15:00", e: "17:00", k: ["hh", "drink"], p: 6 }, 3],   // 10 minutes left: last call
  ["hh-ends-7-noprice", { s: "16:00", e: "19:00", k: ["hh"], p: null }, 3],
  ["hh-ends-7-cheap", { s: "16:00", e: "19:00", k: ["hh"], p: 5 }, 3],
  ["hh-ends-6", { s: "16:00", e: "18:00", k: ["hh"], p: 9 }, 3],
  ["special-ends-6", { s: "12:00", e: "18:00", k: ["food"], p: 10 }, 3],
  ["hh-later-9", { s: "21:00", e: "23:00", k: ["hh"], p: 5 }, 2],
  ["hh-later-6", { s: "18:00", e: "20:00", k: ["hh"], p: 5 }, 2],
  ["late-night", { s: "22:00", e: "01:00", k: ["hh"], p: 5 }, 2],
];
const order = D.map(([n, x, st]) => [n, rankKey(x, st, now)]).sort((a, b) => cmpKey(a[1], b[1])).map((x) => x[0]);
console.log(JSON.stringify({ order, left: minsLeft({ s: "22:00", e: "01:00" }, { min: 23 * 60 + 50 }) }));
"""
    r = subprocess.run([node, "-e", harness], capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    got = json.loads(r.stdout)
    assert got["order"] == ["hh-ends-6", "hh-ends-7-cheap", "hh-ends-7-noprice", "hh-ends-5", "hh-later-6",
                            "hh-later-9", "late-night", "special-ends-6", "allday"], got["order"]
    assert got["left"] == 70                                    # 11:50 pm to 1 am, across midnight


def test_real_seed_places_known_points():
    areas = G.load_areas()
    assert len(areas) > 250
    assert G.area_of(40.7265, -73.9815, areas)["base"] == "East Village"
    wb = G.area_of(40.7144, -73.9566, areas)
    assert wb["borough"] == "Brooklyn" and wb["base"] == "Williamsburg"
    assert G.area_of(40.8079, -73.9455, areas)["base"] == "Harlem"          # 'Harlem (South)' -> one Harlem page
    assert G.area_of(40.7178, -74.0431, areas) is None                     # Jersey City: not NYC


def test_deploy_script_is_guarded():
    with open(os.path.join(REPO, "ops", "site-deploy.sh")) as f:
        sh = f.read()
    assert "cloudflare-site-token" in sh and "wrangler@4 deploy" in sh
    assert "geopages build" in sh and "set -eu" in sh
    assert sh.index("geopages build") < sh.index("wrangler@4 deploy")   # a failed build never deploys
    assert "SITE_DEPLOY_DRY_RUN" in sh
    for must in ("nyc/deals.json", "assets/map.js", "-size +24M"):      # the map's data and code, the per-file cap
        assert must in sh and sh.index(must) < sh.index("wrangler@4 deploy"), must


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
    print("ok test_geopages")
