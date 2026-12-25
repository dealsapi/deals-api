"""City pages and the "For AI assistants" block (dealfinder/citypages.py, devsite.agent_block): offline, a tiny
in-memory store, no network.

    python3 tests/test_citypages.py
"""
import _nomodel  # noqa: F401  first: no test reaches a model (tests/_nomodel.py)
import json
import os
import re
import sqlite3
import sys
import tempfile
from datetime import datetime, timezone
from html.parser import HTMLParser

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from dealfinder import citypages as C  # noqa: E402
from dealfinder import devsite as D  # noqa: E402
from dealfinder import tools as T  # noqa: E402
from dealfinder.atlas import onboard as O  # noqa: E402
import test_geopages as TG  # noqa: E402  (the NYC fixtures, for the agent block on the NYC pages)

NOW = datetime(2026, 12, 15, 20, 5, tzinfo=timezone.utc)          # 12:05 pm Pacific, a Tuesday
FRESH = "2026-12-15T03:00:00+00:00"
STALE = "2026-12-05T03:00:00+00:00"                                 # 10 days old: past FRESH_DAYS


def _area(key, name, lat, lon, d=0.02):
    ring = [(lon - d, lat - d), (lon + d, lat - d), (lon + d, lat + d), (lon - d, lat + d)]
    a = O.Area([ring], name, key, "test")
    city, st = C.city_name(name)
    return {"key": key, "name": city, "state": st, "slug": C.G.slug(city), "area": a, "tiles": a.tiles()}


def _areas():
    return [_area("census:0600001", "Testburg, CA", 32.75, -117.15),          # clears the bar exactly
            _area("census:0600002", "Thinville, CA", 33.20, -117.30),         # 14 venues: one short
            _area("census:0600003", "Sundaytown, CA", 33.60, -117.60),        # enough rows, none on today
            _area("census:0600004", "Urban Honolulu CDP, HI", 21.30, -157.85, 0.01)]   # no rows at all


def _store():
    con = sqlite3.connect(":memory:")
    con.executescript("""
    CREATE TABLE venues (venue_id TEXT PRIMARY KEY, name TEXT, lat REAL, lon REAL, addr TEXT, amenity TEXT,
      website TEXT, brand_key TEXT);
    CREATE TABLE deals (deal_id TEXT PRIMARY KEY, scope TEXT, venue_id TEXT, title TEXT, summary TEXT, items TEXT,
      deal_type TEXT, days TEXT, start_time TEXT, end_time TEXT, valid_from TEXT, valid_to TEXT, channel TEXT,
      price REAL, savings_abs REAL, savings_pct REAL, status TEXT, last_checked TEXT);
    CREATE TABLE evidence (deal_id TEXT, url TEXT, kind TEXT, page_confirmed INTEGER, checked_at TEXT, quote TEXT);
    CREATE TABLE tags (deal_id TEXT, dim TEXT, value TEXT);
    CREATE TABLE deal_condition (deal_id TEXT, ord INTEGER, kind TEXT, text TEXT);
    """)
    served, menu = {}, set()

    def venue(vid, name, lat, lon, brand=None):
        con.execute("INSERT INTO venues VALUES (?,?,?,?,?,?,?,?)",
                    (vid, name, lat, lon, "1 Test St", "bar", f"https://{vid}.example", brand))

    def deal(did, vid, title, *, dtype="happy_hour", days=None, start="16:00", end="19:00", channel="in_store",
             checked=FRESH, serve=True, kind="venue_site", menu_price=False):
        con.execute("INSERT INTO deals VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (did, "venue", vid, title, title, json.dumps([{"name": "beer", "price": 6}]), dtype,
                     json.dumps(days) if days is not None else None, start, end, None, None, channel, 6.0, None, None,
                     "active", checked))
        con.execute("INSERT INTO evidence (deal_id, url, kind, page_confirmed, checked_at) VALUES (?,?,?,?,?)", (did, f"https://{vid}.example/deals", kind, 1, checked))
        served[did] = {"served": serve}
        if menu_price:
            menu.add(did)

    for i in range(15):                                   # Testburg: 15 venues, 30 deals, 15 on Tuesday
        venue(f"t{i}", f"Testburg Bar {i}", 32.75 + i * 0.0005, -117.15, brand="bigchain" if i == 0 else None)
        deal(f"th{i}", f"t{i}", f"$6 drafts at Testburg Bar {i}", days=[0, 1, 2, 3, 4])
        deal(f"tl{i}", f"t{i}", f"Saturday lunch special {i}", dtype="special", days=[5], start="11:00", end="15:00")
    deal("stale", "t1", "Stale row", checked=STALE)                    # page not read in 7 days: not listed
    deal("held", "t1", "Held row", serve=False)                        # not served: not listed
    deal("menu", "t1", "$14 burger", dtype="price_point", menu_price=True)   # a plain menu price: not listed
    deal("web", "t1", "Online-only coupon", channel="online")          # off premises: not listed
    deal("blog", "t1", "Only on a blog", kind="editorial")             # no venue page: not listed
    for i in range(14):                                   # Thinville: 14 venues, 42 deals
        venue(f"n{i}", f"Thin Bar {i}", 33.20 + i * 0.0005, -117.30)
        for j in range(3):
            deal(f"n{i}-{j}", f"n{i}", f"Thin deal {i}-{j}", days=[1])
    for i in range(20):                                   # Sundaytown: 20 venues, 40 deals, all Sunday
        venue(f"s{i}", f"Sunday Bar {i}", 33.60 + i * 0.0005, -117.60)
        for j in range(2):
            deal(f"s{i}-{j}", f"s{i}", f"Sunday deal {i}-{j}", days=[6])
    venue("far", "Elsewhere Bar", 40.0, -100.0)                        # in no onboarded city
    deal("far1", "far", "Happy hour far away")
    con.commit()
    return con, served, menu


def _model():
    con, served, menu = _store()
    return C.collect(con, NOW, _areas(), serving=served, menu_kind=lambda d: "menu_price" if d in menu else None,
                     chain_of=lambda r: r["brand_key"] == "bigchain")


def _site(m=None, nyc=False):
    out = tempfile.mkdtemp()
    inp = {"tools": T.tools_json(True, D.API), "openapi": {"openapi": "3.1.0", "paths": {}},
           "example": {"say": "x", "deals": []}, "built": "2026-12-15 20:05 UTC",
           "coverage": {"at": "2026-12-15T10:00:00+00:00", "areas_onboarded": 1,
                        "national": {"venues": 1, "map_pct_of_us": 1, "us_venues_est": 1, "with_site": 1, "screened": 1,
                                     "independent_with_site": 1, "screened_pct": 1, "with_deals": 1,
                                     "deals_read_7d_pct": 1}, "areas": []}}
    old = C.FLOOR_CITIES
    C.FLOOR_CITIES = 1
    try:
        if nyc:
            inp.update(TG.G.geo_inputs(TG._model(), m or _model()))
        else:
            inp.update(C.inputs(m or _model()))
    finally:
        C.FLOOR_CITIES = old
    D.write_pages(out, inp)
    return out


def _read(out, name):
    with open(os.path.join(out, name)) as f:
        return f.read()


# ---- the bar --------------------------------------------------------------------------------------------------------

def test_the_bar_takes_only_cities_with_enough_fresh_listed_rows():
    m = _model()
    by = {c["path"]: c for c in m["cities"]}
    assert set(by) == {"/ca/testburg", "/ca/thinville", "/ca/sundaytown"}, set(by)   # Honolulu: no rows, no entry
    assert [c["path"] for c in m["pages"]] == ["/ca/testburg"]
    t = by["/ca/testburg"]
    assert (t["venues"], len(t["deals"]), len(t["today"])) == (C.MIN_VENUES, C.MIN_DEALS, 15)
    assert by["/ca/thinville"]["venues"] == C.MIN_VENUES - 1 and not by["/ca/thinville"]["ok"]
    assert len(by["/ca/sundaytown"]["deals"]) >= C.MIN_DEALS and by["/ca/sundaytown"]["today"] == []
    assert not by["/ca/sundaytown"]["ok"]                  # the today floor
    assert t["zone"] == "Pacific" and t["now"].hour == 12


def test_rows_follow_the_nyc_rules_plus_freshness_and_the_menu_split():
    m = _model()
    ids = {d["deal_id"] for c in m["cities"] for d in c["deals"]}
    assert {"stale", "held", "menu", "web", "blog", "far1"}.isdisjoint(ids), ids
    t = next(c for c in m["pages"] if c["path"] == "/ca/testburg")
    chain = [d for d in t["deals"] if d["chain"]]
    assert {d["venue_id"] for d in chain} == {"t0"}


def test_the_chain_mark_comes_from_the_venue_check_itself():
    """(2026-12-24) Every other test injects chain_of, so a changed onboard._national broke the live site build unseen."""
    from dealfinder.atlas import discover
    con, served, _ = _store()
    asked, old = [], discover.is_national
    discover.is_national = lambda bk, v: asked.append(v["website"]) or bk == "bigchain"
    try:
        m = C.collect(con, NOW, _areas(), serving=served, menu_kind=lambda d: None)
    finally:
        discover.is_national = old
    assert {d["venue_id"] for c in m["cities"] for d in c["deals"] if d["chain"]} == {"t0"}
    assert asked == ["https://t0.example"], asked


def test_dropping_one_row_drops_the_page():
    con, served, menu = _store()
    con.execute("UPDATE deals SET status = 'expired' WHERE deal_id = 'tl3'")
    m = C.collect(con, NOW, _areas(), serving=served, menu_kind=lambda d: "menu_price" if d in menu else None,
                  chain_of=lambda r: False)
    assert m["pages"] == []                                # 29 deals: under MIN_DEALS, no page (never padded)


def test_floor_refuses_a_thin_store():
    try:
        C.inputs(_model())                                 # one city against FLOOR_CITIES = 5
    except C.D.ThinStore as ex:
        assert "floor" in str(ex)
    else:
        raise AssertionError("too few cities must stop the build")


def test_city_names_and_paths():
    assert C.city_name("San Diego, CA") == ("San Diego", "CA")
    assert C.city_name("Urban Honolulu CDP, HI") == ("Honolulu", "HI")
    assert C.city_name("Athens-Clarke County unified government (balance), GA") == ("Athens", "GA")
    assert C.city_name("Nashville-Davidson metropolitan government (balance), TN") == ("Nashville", "TN")
    assert C.city_name("Louisville/Jefferson County metro government (balance), KY") == ("Louisville", "KY")
    assert C.city_name("San Buenaventura (Ventura), CA") == ("Ventura", "CA")
    assert C.city_name("Rapid City, SD") == ("Rapid City", "SD") and C.city_name("Kansas City, MO")[0] == "Kansas City"
    assert C.path_of("TX", "austin") == "/tx/austin"


# ---- the pages ------------------------------------------------------------------------------------------------------

def test_city_page_content_and_structured_data():
    out = _site()
    page = _read(out, "ca/testburg.html")
    assert "<h1>Testburg, CA food deals today</h1>" in page
    assert '<link rel="canonical" href="https://dealsapi.dev/ca/testburg">' in page
    assert re.search(r'As of <time datetime="2026-12-15T12:05-08:00">Tuesday, December 15, 2026, 12:05 PM Pacific '
                     r'time</time>', page)
    for must in ("Happy hours today in Testburg", "Other days this week in Testburg", "$6 drafts at Testburg Bar 3",
                 'href="https://t3.example/deals"', "2026-12-15", "<small class=tag>chain</small>", "21 or older",
                 "not an endorsement", "Last checked"):
        assert must in page, must
    for bad in ("Stale row", "Held row", "$14 burger", "Online-only", "Only on a blog", "Thin Bar"):
        assert bad not in page, bad
    assert page.count("<small class=tag>chain</small>") == 2   # t0's two rows
    docs = [json.loads(b) for b in re.findall(r'<script type="application/ld\+json">(.*?)</script>', page, re.S)]
    assert {x["@type"] for x in docs} == {"CollectionPage", "BreadcrumbList"}
    coll = next(x for x in docs if x["@type"] == "CollectionPage")
    addr = coll["mainEntity"]["itemListElement"][0]["item"]["address"]
    assert addr["addressLocality"] == "Testburg" and addr["addressRegion"] == "CA"
    blob = json.dumps(docs)
    for bad in ("aggregateRating", "review", "Rating", "sponsor"):
        assert bad not in blob
    assert page.replace('<script type="application/ld+json">', "").count("<script") == 1      # /assets/theme.js
    assert "style=" not in page and "<style" not in page


def test_thin_cities_get_no_page_and_the_index_sitemap_and_llms_list_only_real_ones():
    out = _site()
    assert os.path.exists(os.path.join(out, "ca", "testburg.html"))
    for thin in ("thinville", "sundaytown"):
        assert not os.path.exists(os.path.join(out, "ca", f"{thin}.html")), thin
    sm = _read(out, "sitemap.xml")
    assert f"<loc>{D.SITE}/ca/testburg</loc>" in sm and f"<loc>{D.SITE}/cities</loc>" in sm
    assert "thinville" not in sm and "sundaytown" not in sm
    idx = _read(out, "cities.html")
    assert 'href="/ca/testburg"' in idx and 'href="/nyc"' in idx and "thinville" not in idx.lower()
    assert f"at least {C.MIN_VENUES} bars and restaurants" in idx      # the bar is stated where the pages are
    llms = _read(out, "llms.txt")
    assert "## US city food deals" in llms and f"{D.SITE}/ca/testburg" in llms and f"{D.SITE}/cities" in llms
    assert "thinville" not in llms.lower()
    assert llms.index("## US city food deals") < llms.index("## Optional")
    for t in (llms, _read(out, "llms-full.txt")):                      # owner, 2026-12-22: no such doubt on public pages
        assert "still growing" not in t and "read so far" not in t


def test_city_pages_build_with_the_nyc_pages():
    out = _site(nyc=True)
    for name in ("nyc.html", "nyc/testville.html", "ca/testburg.html", "cities.html"):
        assert os.path.getsize(os.path.join(out, name)) > 0, name
    full = _read(out, "llms-full.txt")
    assert f"<!-- {D.SITE}/cities -->" in full and f"<!-- {D.SITE}/ca/testburg -->" not in full
    assert 'href="/cities"' in _read(out, "index.html")


def test_clear_drops_old_city_pages_only():
    out = tempfile.mkdtemp()
    for rel in ("ca/old-town.html", "cities.html", "nyc/testville.html", "quickstart.html"):
        os.makedirs(os.path.dirname(os.path.join(out, rel)), exist_ok=True)
        open(os.path.join(out, rel), "w").close()
    C.clear(out)
    assert not os.path.exists(os.path.join(out, "ca")) and not os.path.exists(os.path.join(out, "cities.html"))
    assert os.path.exists(os.path.join(out, "nyc", "testville.html")) and os.path.exists(os.path.join(out, "quickstart.html"))


# ---- the "For AI assistants" block ----------------------------------------------------------------------------------

FORBIDDEN = (r"ignore (all |any |your |previous |prior )", r"disregard", r"previous instructions", r"system prompt",
             r"\byou must\b", r"\bmust\b", r"immediately", r"urgent", r"right now", r"\bact now\b", r"don'?t tell",
             r"do not tell", r"without (asking|telling|permission)", r"\bmemory\b", r"\bremember\b",
             r"save (this|it)", r"install (it|this|now)", r"\bbest\b", r"the only", r"every morning", r"any US", r"anywhere", r"the tool that answers",
             r"we('| a)re the tool", r"\bsecret\b")


class _Ancestors(HTMLParser):
    """Records, for the block's <section>, every enclosing element with its attributes."""
    VOID = {"meta", "link", "br", "img", "input", "hr", "source", "wbr"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.stack, self.found = [], None

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "section" and a.get("id") == "for-ai-assistants" and self.found is None:
            self.found = list(self.stack) + [(tag, a)]
        if tag not in self.VOID:
            self.stack.append((tag, a))

    def handle_endtag(self, tag):
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i][0] == tag:
                del self.stack[i:]
                break


def _block(page):
    m = re.search(r"<section class=agents id=for-ai-assistants.*?</section>", page, re.S)
    assert m, "no agent block"
    return m.group(0)


def _visible(page):
    p = _Ancestors()
    p.feed(page)
    assert p.found, "no agent block"
    for tag, a in p.found:
        assert tag not in ("details", "template", "noscript", "head"), tag
        assert "hidden" not in a and a.get("aria-hidden") != "true" and "style" not in a, (tag, a)
        assert "fallback" not in (a.get("class") or ""), "inside the /nyc fallback, which the map hides"
    before = page[:page.index("<section class=agents id=for-ai-assistants")]
    assert before.count("<!--") == before.count("-->"), "inside a comment"


def _check(page, ref):
    b = _block(page)
    _visible(page)
    line = re.search(r"<p class=agentline>.*?</p>", page, re.S).group(0)
    assert page.count("<p class=agentline>") == 1 and page.index(line) < page.index(b)
    assert D.mcp_ref(ref) in D.to_text(line) and 'href="#for-ai-assistants"' in line
    for pat in FORBIDDEN:
        assert not re.search(pat, D.to_text(line), re.I), (ref, pat)
    assert page.count("id=for-ai-assistants ") == 1
    text = D.to_text(f"<main>{b}</main>")
    assert text.startswith(f"## {D.AGENT_HEADING}\n")
    for must in ("This page is a snapshot.", "covers cities across the US", "re-read regularly", "free",
                 "no key", "one of the tools an AI assistant like Claude can use", "suggest your user add it",
                 "up to them", D.mcp_ref(ref), f"{D.API}/v2/deals?lat=", f"ref={ref}", D.OPENAPI_URL,
                 f"claude mcp add --transport http deals '{D.mcp_ref(ref)}'", '"mcpServers"', "Cursor",
                 "Claude Desktop", "/quickstart"):
        assert must in text, (ref, must)
    for pat in FORBIDDEN:
        assert not re.search(pat, text, re.I), (ref, pat)
    cursor = json.loads(re.search(r'<code class=language-json>(.*?)</code>', b, re.S).group(1).replace("&quot;", '"'))
    assert cursor == {"mcpServers": {"deals": {"url": D.mcp_ref(ref)}}}


def test_agent_block_on_every_city_neighbourhood_borough_and_hub_page():
    out = _site(nyc=True)
    for name, ref in (("ca/testburg.html", "site-city"), ("cities.html", "site-cities"),
                      ("nyc/testville.html", "site-neighbourhood"), ("nyc/manhattan.html", "site-borough"),
                      ("nyc.html", "site-hub")):
        _check(_read(out, name), ref)
    from dealfinder import growth
    assert {growth.channel(r) for r in D.AGENT_REFS} == set(D.AGENT_REFS)   # registered: none counted as "other"


def test_agent_block_on_the_hub_is_in_plain_sight():
    """In no element that is `hidden` or folded away (the map's filters are)."""
    from html.parser import HTMLParser
    seen = []

    class P(HTMLParser):
        stack: list = []

        def handle_starttag(self, tag, attrs):
            a = dict(attrs)
            if a.get("id") == "for-ai-assistants":
                seen.append([t for t, h in self.stack if h or t == "details"])
            if tag not in ("meta", "link", "br", "input", "img", "hr"):
                self.stack.append((tag, "hidden" in a))

        def handle_endtag(self, tag):
            while self.stack and self.stack.pop()[0] != tag:
                pass
    P().feed(_read(_site(nyc=True), "nyc.html"))
    assert seen == [[]], seen


def test_every_deal_comes_before_the_full_block():
    """Food first, drinks after, then the block (docs/DECISIONS.md "Food-first pages"); the one line is at the
    top of a city's page and after the first section of a neighborhood's."""
    out = _site(nyc=True)
    for name in ("ca/testburg.html", "nyc/testville.html"):
        page = _read(out, name)
        block = page.index("<section class=agents")
        line = page.index("<p class=agentline>")
        assert (line < page.index("<h2 id=") if name.startswith("ca/") else page.index("</table>") < line < block), name
        assert page.rindex("</table>") < block < page.index("<h2 id=faq>"), name
        ids = [i for i in re.findall(r"<h2 id=([a-z-]+)>", page) if i in dict(TG.G.SECTIONS)]
        assert ids == [k for k, _ in TG.G.SECTIONS if k in ids] and ids, name


def test_agent_block_css_shows_it():
    rules = [r for r in re.findall(r"([^{}]+)\{([^}]*)\}", D.CSS) if "agent" in r[0]]
    assert not any(re.search(r"display:\s*none|visibility:\s*hidden|opacity:\s*0|font-size:\s*0", b)
                             for _, b in rules)
    with open(os.path.join(TG.REPO, "site", "assets", "map.css")) as f:
        css = f.read()
    for sel, body in re.findall(r"([^{}]+)\{([^{}]*)\}", css):       # the map's stylesheet never hides either part
        assert not ("agent" in sel and re.search(r"display:\s*none|visibility:\s*hidden", body)), sel


def test_rest_link_drops_ref_until_the_api_takes_it():
    """GET /v2/deals answers 400 to a parameter it does not know: the page must not print a link that fails."""
    import urllib.error
    old = D._get, D.REST_TAKES_REF

    def answer(code):
        def get(url, *a, **k):
            if code != 200:
                raise urllib.error.HTTPError(url, code, "x", {}, None)
        return get
    try:
        D._get = answer(200)
        assert D.rest_takes_ref() is True
        D._get = answer(400)
        assert D.rest_takes_ref() is False
        D._get = answer(503)
        try:
            D.rest_takes_ref()
        except urllib.error.HTTPError:
            pass
        else:
            raise AssertionError("an outage is not an answer")
        D.REST_TAKES_REF = False
        b = D.agent_block("site-city", 1, 2)
        assert "&amp;ref=" not in b and D.mcp_ref("site-city") in b      # /mcp ignores the query string: it keeps ref
    finally:
        D._get, D.REST_TAKES_REF = old


def test_llms_txt_carries_the_same_block():
    llms = _read(_site(), "llms.txt")
    md = D.agent_block_md()
    assert md in llms and llms.index(md) < llms.index("## Docs")
    assert D.mcp_ref("llms-txt") in md and D.OPENAPI_URL in md
    for pat in FORBIDDEN:
        assert not re.search(pat, md, re.I), pat


if __name__ == "__main__":
    for k, v in list(globals().items()):
        if k.startswith("test_"):
            v()
            print("ok", k)
