"""NYC neighbourhood pages (dealfinder/geopages.py): offline, a tiny in-memory store, no network.

    python3 tests/test_geopages.py
"""
import _nomodel  # noqa: F401  first: no test reaches a model (tests/_nomodel.py)
import html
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
    CREATE TABLE venues (venue_id TEXT PRIMARY KEY, name TEXT, lat REAL, lon REAL, addr TEXT, amenity TEXT, website TEXT,
      brand_key TEXT);
    CREATE TABLE deals (deal_id TEXT PRIMARY KEY, scope TEXT, venue_id TEXT, title TEXT, summary TEXT, items TEXT,
      deal_type TEXT, days TEXT, start_time TEXT, end_time TEXT, valid_from TEXT, valid_to TEXT, channel TEXT,
      price REAL, savings_abs REAL, savings_pct REAL, status TEXT, last_checked TEXT);
    CREATE TABLE evidence (deal_id TEXT, url TEXT, kind TEXT, page_confirmed INTEGER, checked_at TEXT, quote TEXT);
    CREATE TABLE tags (deal_id TEXT, dim TEXT, value TEXT);
    CREATE TABLE deal_condition (deal_id TEXT, ord INTEGER, kind TEXT, text TEXT);
    CREATE TABLE requests (id INTEGER, lat REAL, lon REAL);
    CREATE TABLE demand_cell (cell TEXT, n INTEGER);
    """)
    served = {}

    def venue(vid, name, lat, lon, amenity="bar", addr="1 Test St"):
        con.execute("INSERT INTO venues VALUES (?,?,?,?,?,?,?,NULL)", (vid, name, lat, lon, addr, amenity, f"https://{vid}.example"))

    def deal(did, vid, title, *, dtype="happy_hour", days=None, start="16:00", end="19:00", channel="in_store",
             price=7.0, serve=True, kind="venue_site", status="active", url=None):
        con.execute("INSERT INTO deals VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (did, "venue", vid, title, title, json.dumps([{"name": "beer", "price": price}]), dtype,
                     json.dumps(days) if days is not None else None, start, end, None, None, channel, price, None,
                     None, status, "2026-12-15T03:00:00+00:00"))
        con.execute("INSERT INTO evidence (deal_id, url, kind, page_confirmed, checked_at) VALUES (?,?,?,?,?)", (did, url or f"https://{vid}.example/happy-hour", kind, 1,
                                                                 "2026-12-15T03:00:00+00:00"))
        served[did] = {"served": serve}

    for i in range(3):                                   # Testville North: three bars
        venue(f"n{i}", f"North Bar {i}", 40.73 + i * 0.001, -73.98)
        deal(f"dn{i}", f"n{i}", f"$7 drafts at North Bar {i}", days=[0, 1, 2, 3, 4])
    venue("s0", "South <Pub>", 40.71, -73.98, amenity="pub")          # Testville South: same page
    deal("ds0", "s0", "Late-night $5 shots", start="22:00", end="01:00", price=5.0)
    deal("ds1", "s0", "Half-price wings on Sunday", dtype="percent_off", days=[6], start=None, end=None, price=None)
    deal("ds2", "s0", "$5 pierogi", dtype="special", start=None, end=None, price=5.0)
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


def test_a_place_the_map_holds_twice_is_one_pin_with_both_records_deals():
    con, served = _store()
    G.MIN_VENUES, G.FLOOR = 2, 0
    before = {r[0] for r in con.execute("SELECT deal_id || venue_id FROM deals")}
    for vid, name, addr, site in (("node/7", "Quill St. Bar", None, "https://quill.example"),
                                  ("geo/aa", "Quill Street Bar", "9 Quill Street", "http://www.quill.example/"),
                                  ("node/8", "Quill Cafe", "9 Quill Street", "https://quill.example/cafe")):
        con.execute("INSERT INTO venues VALUES (?,?,40.731,-73.981,?,'bar',?,NULL)", (vid, name, addr, site))
        did = "q" + vid
        con.execute("INSERT INTO deals SELECT ?, scope, ?, ?, summary, items, deal_type, days, start_time, end_time, "
                    "valid_from, valid_to, channel, price, savings_abs, savings_pct, status, last_checked FROM deals "
                    "WHERE deal_id='dn0'", (did, vid, f"Offer of {vid}"))
        con.execute("INSERT INTO evidence (deal_id, url, kind, page_confirmed, checked_at) VALUES (?,'https://quill.example/deals','venue_site',1,'2026-12-15')", (did,))
        served[did] = {"served": True}
    m = G.collect(con, NOW, _areas(), serving=served, menu_kind=NOT_A_MENU)
    quill = {v[0]: v for v in G.map_data(m)["venues"] if v[0].startswith("Quill")}
    assert set(quill) == {"Quill St. Bar", "Quill Cafe"}, "the map's own entry stands for both; the cafe is its own"
    assert [d["t"] for d in quill["Quill St. Bar"][5]] == ["Offer of geo/aa", "Offer of node/7"]
    assert quill["Quill St. Bar"][3] == "9 Quill Street", "the address only the other record has"
    assert before <= {r[0] for r in con.execute("SELECT deal_id || venue_id FROM deals")}, "the store is not rewritten"


def test_a_listed_deal_only_some_can_get_says_so():
    con, served = _store()
    G.MIN_VENUES, G.FLOOR = 2, 0
    con.execute("INSERT INTO tags VALUES ('dn0', 'gate', 'industry')")
    con.execute("UPDATE deals SET title = '$7 drafts for teachers' WHERE deal_id = 'dn1'")
    con.execute("INSERT INTO tags VALUES ('dn1', 'audience', 'teacher')")
    m = G.collect(con, NOW, _areas(), serving=served, menu_kind=NOT_A_MENU)
    rows = {d["t"]: d for v in G.map_data(m)["venues"] for d in v[5]}
    assert "service-industry workers only" in rows["$7 drafts at North Bar 0"]["c"]
    assert not rows["$7 drafts for teachers"].get("c"), "the title says it"


NOT_A_MENU = lambda did: None                                     # noqa: E731  no plain menu prices in this store


def _model(monkey_min=2):
    con, served = _store()
    G.MIN_VENUES, G.FLOOR = monkey_min, 0
    return G.collect(con, NOW, _areas(), serving=served, menu_kind=NOT_A_MENU)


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


def test_one_offer_in_two_wordings_is_listed_once():
    base = {"source": "https://a.example/", "venue_name": "Cafe", "addr": "1 Test St", "days": [1], "start_time": "10:00",
            "end_time": "14:00", "deal_type": "price_point"}
    rows = [{**base, "venue_id": v, "deal_id": i, "title": t} for v, i, t in (
        ("v1", "a", "Taco tuesday$2.99 single taco, carnitas, carne asada or chicken. dine-in only, Tue 10am-2pm"),
        ("v1", "b", "$2.99 single tacos (carnitas, carne asada or chicken) on Tuesdays 10am-2pm, dine-in only"),
        ("v1", "c", "$2.99 single fish taco, Tue 10am-2pm"),
        ("v1", "d", "$5 beers, Tue 10am-2pm"), ("v1", "e", "$5 beers and $9 wine, Tue 10am-2pm"),
        ("v2", "f", "$5 beers, Tue 10am-2pm (bar)"), ("v3", "g", "$4 wings, Tue 10am-2pm"),
        ("v3", "h", "Tuesday happy hour 10am-2pm: $4 wings"))]           # (the happy hour is the row that stays)
    assert [d["deal_id"] for d in G.dedupe(rows)] == ["b", "c", "e", "f", "h"], G.dedupe(rows)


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


def test_a_row_with_nothing_to_eat_or_drink_is_not_listed():
    con, served = _store()
    G.MIN_VENUES, G.FLOOR = 2, 0
    con.execute("UPDATE deals SET title = 'Free pool, Mon & Wed', items = '[{\"name\": \"pool\", \"price\": 0.0}]' WHERE deal_id = 'dn1'")
    con.execute("UPDATE deals SET title = 'Free pool and $5 Modelo, Mon' WHERE deal_id = 'dn2'")
    m = G.collect(con, NOW, _areas(), serving=served, menu_kind=NOT_A_MENU)
    ids = {d["deal_id"] for p in m["pages"].values() for d in p["deals"]}
    assert "dn1" not in ids and "dn2" in ids, ids


def test_parts_share_a_page_and_thin_areas_go_to_the_borough():
    m = _model()
    assert set(m["pages"]) == {"testville"}, m["pages"].keys()
    p = m["pages"]["testville"]
    assert p["borough"] == "Manhattan" and p["venues"] == 4 and len(p["ntas"]) == 2
    assert [d["deal_id"] for d in m["thin"]["Brooklyn"]] == ["db0"]
    m3 = _model(monkey_min=5)                               # below the bar: no neighbourhood page at all
    assert m3["pages"] == {} and len(m3["thin"]["Manhattan"]) == 6


def test_floor_refuses_a_thin_store():
    con, served = _store()
    G.MIN_VENUES, G.FLOOR = 2, 1000
    try:
        G.collect(con, NOW, _areas(), serving=served, menu_kind=NOT_A_MENU)
    except G.D.ThinStore as ex:
        assert "floor" in str(ex)
    else:
        raise AssertionError("a store with too few rows must stop the build")
    finally:
        G.FLOOR = 0


def test_only_a_thin_store_has_its_own_exit_code():
    real = G.build
    def stop(ex):
        def build(*a):
            raise ex
        return build
    try:
        G.build = stop(G.D.ThinStore("only 3"))
        assert G.main(["build"]) == G.D.THIN_EXIT == 90       # ops/ship.sh and ops/site-deploy.sh name the number
        G.build = stop(RuntimeError("only 3"))
        try:
            G.main(["build"])
        except RuntimeError:
            pass
        else:
            raise AssertionError("a crash stays a crash")
    finally:
        G.build = real


def test_reads_no_request_or_demand_data():
    con, served = _store()
    sql = []
    con.set_trace_callback(sql.append)
    G.MIN_VENUES, G.FLOOR = 2, 0
    G.collect(con, NOW, _areas(), serving=served, menu_kind=NOT_A_MENU)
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
    assert "## NYC food deals" in llms and f"{D.SITE}/nyc/testville" in llms
    assert llms.index("## NYC food deals") < llms.index("## Optional")
    full = _read(out, "llms-full.txt")
    assert f"<!-- {D.SITE}/nyc -->" in full and f"<!-- {D.SITE}/nyc/manhattan -->" in full
    assert f"<!-- {D.SITE}/nyc/testville -->" not in full  # neighbourhood pages: listed in llms.txt, not copied
    assert 'href="/nyc/testville"' in _read(out, "coverage.html")
    links = lambda t: set(re.findall(r'href="(/[^"]*)"', t))                          # noqa: E731
    block, home, hub = links(G.links_html(_model())), links(_read(out, "index.html")), links(_read(out, "nyc.html"))
    assert "/nyc" in home and not home & (block - {"/nyc"}) and block - {"/nyc"} <= hub     # the block is /nyc's own


def test_area_page_content():
    m = _model()
    page = _read(_site(m), "nyc/testville.html")
    assert "<h1>Testville, NYC: happy hours</h1>" in page
    assert '<link rel="canonical" href="https://dealsapi.dev/nyc/testville">' in page
    assert re.search(r'As of <time datetime="2026-12-15T06:05-05:00">Tuesday, December 15, 2026, 6:05 AM', page)
    for must in ("North Bar 1", "$7 drafts at North Bar 1", "Mon–Fri", "4 pm–7 pm", "2026-12-15",
                 'href="https://n1.example/happy-hour"', "Dine-in only", "on today", D.MCP_URL, 'href="/quickstart"',
                 "/v2/deals?lat=", "For AI assistants", "21 or older", "drink responsibly", "not an endorsement", "Last checked"):
        assert must in page, must
    assert "South &lt;Pub&gt;" in page and "South <Pub>" not in page       # venue text is escaped
    assert "Pier Tavern" not in page                                       # another area's deal
    assert "Held row" not in page and "Online-only" not in page


def test_descriptions_fit_a_results_page():
    out = _site(_model())
    for name in ("nyc.html", "nyc/manhattan.html", "nyc/testville.html"):
        desc = html.unescape(re.search(r'<meta name="description" content="([^"]*)"', _read(out, name))[1])
        assert len(desc) <= G.DESC_MAX, (name, desc)
    # the first sentence of a neighborhood page fits for every group of areas in the seed that may share a page
    what = "lunch specials, food specials and happy hours"
    for boro, base in {(a["borough"], a["base"]) for a in G.load_areas()}:
        inside = "NYC" if boro == "Manhattan" else f"{boro}, NYC"
        got = G.meta_desc(f"9,999 deals at 999 places in {G.display_name(base)}, {inside}: {what}.", "x" * 200)
        assert len(got) <= G.DESC_MAX and got.endswith("."), (len(got), got)


def test_landmark_section_is_the_citys_fresh_food_nearest_first_and_once():
    m = _model()
    page, base = m["pages"]["testville"], m["pages"]["testville"]["deals"][0]
    def deal(i, metres, title="$9 burger", **kw):                 # that many metres north of the landmark
        return {**base, "deal_id": f"d{i}", "venue_id": f"v{i}", "venue_name": f"Place {i}", "title": title, "items": [],
                "lat": 40.72 + metres / 111195, "lon": -73.98, "checked": "2026-12-15", **kw}
    near = [deal(i, x) for i, x in enumerate((500, 100, 400, 200))]
    other = deal(4, 300, group=("Manhattan", "Otherville"))      # over the line, in the next neighborhood
    left_out = [deal(5, 10, "$5 beer"), deal(6, 20, checked="2026-11-30"), deal(7, G.NEAR_M + 20)]
    two = {"testville": page, "otherville": {**page, "slug": "otherville", "base": "Otherville", "deals": [other]}}
    was = G.landmarks, G.load_areas
    def show(ds, kind="tower"):
        G.landmarks = lambda: {"landmarks": [{"name": "Test Tower", "kind": kind, "lat": 40.72, "lon": -73.98}]}
        G.load_areas = lambda: _areas_
        return dict(G.near_html({**m, "pages": {**two, "testville": {**page, "deals": ds}}}))
    _areas_ = _areas()
    try:
        got = show(near + left_out)
        assert list(got) == ["testville"] and re.findall(r"Place \d", got["testville"]) == [f"Place {i}" for i in (1, 3, 4, 2, 0)], got
        # one a place: food alone before food with drinks
        both = show(near + [deal(1, 100, "$6 beer and $6 sliders", deal_id="a")])["testville"]
        assert both.count("Place 1") == 1 and "sliders" not in both
        assert show(near[1:]) == {} and show(near, kind="park") == {}
    finally:
        G.landmarks, G.load_areas = was


def test_structured_data_is_valid_and_honest():
    m = _model()
    out = _site(m)
    for name in ("nyc.html", "nyc/manhattan.html", "nyc/testville.html"):
        page = _read(out, name)
        scripts = re.findall(r"<script([^>]*)>(.*?)</script>", page, re.S)
        code = [a for a, _ in scripts if 'type="application/ld+json"' not in a]
        # every page loads the theme button's script; the map page also one module; all from this origin
        assert code == [' src="/assets/theme.js"'] + ([' type="module" src="/assets/map.js" fetchpriority=low'] if name == "nyc.html" else []), (name, code)
        scripts = [(a, b) for a, b in scripts if 'type="application/ld+json"' in a]
        assert scripts, name
        docs = [json.loads(b) for _, b in scripts]
        types = {x["@type"] for x in docs}
        assert {"CollectionPage", "BreadcrumbList"} <= types and "FAQPage" not in types, (name, types)
        blob = json.dumps(docs)
        for bad in ("aggregateRating", "review", "Rating", "award", "sponsor"):
            assert bad not in blob, (name, bad)
        assert "style=" not in page and "<style" not in page
    docs = [json.loads(b) for b in re.findall(r'<script type="application/ld\+json">(.*?)</script>', _read(out, "nyc/testville.html"), re.S)]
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
    page = _read(out, "nyc/testville.html")
    assert "<h3>What time is happy hour in Testville?</h3>" in page


def test_hub_lists_todays_food_deals():
    m = _model()
    page = _read(_site(m), "nyc.html")
    assert '<h1 id=ptitle>NYC food deals <span class=sub>Tuesday, December 15, 2026</span></h1>' in page
    assert "Deals on today, Tuesday, by neighborhood" in page
    assert "$5 pierogi" in page                              # food, every day
    assert "$7 drafts" in page and page.index("$5 pierogi</td>") < page.index("$7 drafts")      # happy hours too, after food
    assert "Half-price wings" not in page                    # food, but on Sundays
    assert 'href="/nyc/testville"' in page and 'href="/nyc/brooklyn#elsewhere"' in page


# ---- the map (/nyc) ---------------------------------------------------------------------------------------------

DEAL_KEYS = {"t", "k", "d", "s", "e", "p", "pt", "h", "u", "ck", "c", "vf", "vt"}
TOP_KEYS = {"v", "as_of", "tz", "boroughs", "areas", "venues", "counts", "note", "source", "place"}


def test_map_data_shape_and_only_venue_facts():
    m = _model()
    files = G.map_files(m)
    assert set(files) == {"nyc/deals.json", "nyc/areas.json", "nyc/landmarks.json"}
    d = json.loads(files["nyc/deals.json"])
    assert set(d) == TOP_KEYS and d["v"] == G.MAP_DATA_VERSION and d["as_of"] == "2026-12-15T06:05-05:00"
    assert d["boroughs"] == list(G.BOROUGHS) and d["counts"] == {"deals": 7, "venues": 5}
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
    m = G.collect(con, NOW, _areas(), serving=served, menu_kind=NOT_A_MENU)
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
    assert '<body class="mapped cols">' in page and '<script type="module" src="/assets/map.js" fetchpriority=low></script>' in page
    assert "deals.json" not in page and "maplibre" not in page                      # the script gets both, after the page is up
    assert re.search(r"<input type=radio name=fd id=fd-b [^>]*checked>", page)          # Food and Drinks both start on
    assert "<input type=radio name=when id=w-now value=now checked>" in page
    for el in ("map", "tools", "filters", "count", "list"):
        assert re.search(rf'id={el}\b[^>]*\bhidden\b', page), el                # shown by the script only
    shown = re.sub(r"<details class=tools.*?</details>", "", page, flags=re.S)      # the page less the map's own controls
    for must in ('href="/nyc/manhattan"', 'href="/nyc/brooklyn"', 'href="/nyc/testville"', "$5 pierogi",
                 'href="https://s0.example/happy-hour"', "<h2 id=faq>Questions</h2>", "21 or older"):
        assert must in shown, must
    hidden = re.findall(r"<(\w+)[^>]* hidden\b[^>]*>(.*?)</\1>", shown, re.S)
    assert all(not text.strip() for _, text in hidden), hidden               # nothing with words in it is hidden
    assert "As of <time" in shown and "drink responsibly" in shown and 'href="/quickstart"' in shown
    assert "OpenFreeMap" in shown and "openstreetmap.org/copyright" in shown and "Wikidata" in shown


def test_static_pages_link_into_the_map():
    m = _model()
    out = _site(m)
    assert 'href="/nyc?n=testville"' in _read(out, "nyc/testville.html")
    assert 'href="/nyc?b=brooklyn"' in _read(out, "nyc/brooklyn.html")
    for name in ("nyc/deals.json", "nyc/areas.json", "nyc/landmarks.json", "assets/map.js"):
        assert os.path.getsize(os.path.join(out, name)) > 0, name
    assert _read(out, "nyc/testville.html").replace('<script type="application/ld+json">', "").count("<script") == 1      # theme.js


def test_map_script_keeps_the_position_in_the_browser():
    with open(os.path.join(REPO, "site", "assets", "map.js")) as f:
        js = f.read()
    assert "navigator.geolocation.getCurrentPosition" in js
    for bad in ("localStorage", "sessionStorage", "document.cookie", "sendBeacon", "XMLHttpRequest", "watchPosition"):
        assert bad not in js, bad
    fetches = re.findall(r'fetch\(([^)]*)\)', js)
    assert sorted(fetches) == ['BASE + "/areas.json"', 'BASE + "/landmarks.json"', 'STYLE_URL + name', 'US || BASE + "/deals.json"'], fetches
    assert 'const STYLE_URL = "https://tiles.openfreemap.org/styles/";' in js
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


def test_map_order_goes_by_time_and_puts_last_call_below():
    """No position -> on now (ending soonest; a stated, lower price first), then those ending within
    15 minutes ("last call"), then later today, all-day last. Food or drink makes no difference: the switches do that."""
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
  ["food-ends-5", { s: "15:00", e: "17:00", k: ["hh", "food"], p: 6 }, 3],   // 10 minutes left: last call
  ["food-ends-7-noprice", { s: "16:00", e: "19:00", k: ["hh", "food"], p: null }, 3],
  ["food-ends-7-cheap", { s: "16:00", e: "19:00", k: ["hh", "food"], p: 5 }, 3],
  ["food-ends-6", { s: "16:00", e: "18:00", k: ["hh", "food"], p: 9 }, 3],
  ["drinks-end-6", { s: "12:00", e: "18:00", k: ["hh", "drink"], p: 10 }, 3],
  ["food-later-9", { s: "21:00", e: "23:00", k: ["hh", "food"], p: 5 }, 2],
  ["food-later-6", { s: "18:00", e: "20:00", k: ["hh", "food"], p: 5 }, 2],
  ["late-night", { s: "22:00", e: "01:00", k: ["hh", "food"], p: 5 }, 2],
];
const order = D.map(([n, x, st]) => [n, rankKey(x, st, now)]).sort((a, b) => cmpKey(a[1], b[1])).map((x) => x[0]);
console.log(JSON.stringify({ order, left: minsLeft({ s: "22:00", e: "01:00" }, { min: 23 * 60 + 50 }) }));
"""
    r = subprocess.run([node, "-e", harness], capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    got = json.loads(r.stdout)
    assert got["order"] == ["food-ends-6", "drinks-end-6", "food-ends-7-cheap", "food-ends-7-noprice", "food-ends-5",
                            "food-later-6", "food-later-9", "late-night", "allday"], got["order"]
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
    assert "cloudflare-site-token" in sh and "wrangler.sh\" deploy" in sh
    assert "geopages build" in sh and "set -eu" in sh
    assert sh.index("geopages build") < sh.index("wrangler.sh\" deploy")   # a failed build never deploys
    assert "SITE_DEPLOY_DRY_RUN" in sh
    for must in ("nyc/deals.json", "assets/map.js", "-size +24M"):      # the map's data and code, the per-file cap
        assert must in sh and sh.index(must) < sh.index("wrangler.sh\" deploy"), must


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
    print("ok test_geopages")
