"""dealsapi.dev developer site (dealfinder/devsite.py): offline build from the in-repo tool registry, no network."""
import _nomodel  # noqa: F401  first: no test reaches a model (tests/_nomodel.py)
import json
import os
import re
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from dealfinder import devsite as d  # noqa: E402
from dealfinder import tools as T  # noqa: E402

COVERAGE = {"at": "2026-12-15T15:40:10+00:00", "areas_onboarded": 2, "areas_complete": 0,
            "national": {"venues": 1000, "map_pct_of_us": 1.0, "us_venues_est": 100000, "with_site": 800,
                         "screened": 300, "independent_with_site": 600, "screened_pct": 50.0, "with_deals": 90,
                         "deals_read_7d_pct": 93.0},
            "areas": [{"area": "New York, NY", "venues": 700, "with_site": 600, "screened_pct": 99.2, "with_deals": 80,
                       "status": "partial"},
                      {"area": "bbox 1,2,3,4", "venues": 10, "with_site": 5, "screened_pct": 1, "with_deals": 1,
                       "status": "partial"}]}
REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _build():
    out = tempfile.mkdtemp()
    inp = {"tools": T.tools_json(True, d.API),
           "openapi": {"openapi": "3.1.0", "servers": [{"url": d.API}],
                       "paths": {"/v2/deals": {"get": {"summary": "Deals near a point",
                                                       "parameters": [{"name": "lat", "in": "query"}]}}}},
           "example": {"say": "<b>Two</b> deals", "deals": []}, "coverage": COVERAGE, "built": "2026-12-15 16:00 UTC"}
    d.write_pages(out, inp)
    return out


def _read(out, name):
    with open(os.path.join(out, name)) as f:
        return f.read()


def test_invite_to_write_in():
    """(2026-12-21) the owner's invitation: home, quickstart, every guide and both llms.txt files."""
    from dealfinder import guides, web
    inp = {"built": "2026-12-21", "built_day": "2026-12-21"}
    for fn in [d.page_home, d.page_quickstart, *guides.PAGES]:
        body = fn(dict(inp))[4]
        assert "Building something with this?" in body and "mailto:hello@dealsapi.dev" in body, body[:80]
    assert d.INVITE.format(email=d.HELLO) in d.llms_txt("")
    assert d.INVITE.format(email="{HELLO}") in " ".join(web.LLMS.split())     # filled in when served


def test_every_page_and_document_is_written():
    out = _build()
    for name in ("index.html", "quickstart.html", "reference.html", "coverage.html", "limits.html", "data.html",
                 "terms.html", "privacy.html", "404.html", "style.css", "icon.svg", "icon-512.png", "tools.json", "openapi.json", "llms.txt",
                 "llms-full.txt", "sitemap.xml", "robots.txt"):
        assert os.path.getsize(os.path.join(out, name)) > 0, name


def test_pages_run_no_script_and_carry_canonical_and_description():
    out = _build()
    for name, path in (("index.html", "/"), ("quickstart.html", "/quickstart"), ("privacy.html", "/privacy")):
        page = _read(out, name)
        scripts = re.findall(r"<script([^>]*)>", page)
        assert all('type="application/ld+json"' in s for s in scripts), name
        assert f'<link rel="canonical" href="{d.SITE}{path}">' in page
        assert '<meta name="description"' in page and "<title>" in page
        assert "style=" not in page and "<style" not in page   # CSP style-src 'self' only


def test_example_text_is_escaped():
    page = _read(_build(), "index.html")
    assert "<b>Two</b>" not in page and "&lt;b&gt;Two&lt;/b&gt;" in page


def test_jsonld_is_valid_and_names_the_api():
    page = _read(_build(), "index.html")
    blocks = [json.loads(b) for b in re.findall(r'<script type="application/ld\+json">(.*?)</script>', page)]
    types = {b["@type"] for b in blocks}
    assert {"Organization", "WebAPI", "SoftwareApplication", "WebSite"} <= types


def test_reference_lists_every_public_tool_with_its_arguments():
    page = _read(_build(), "reference.html")
    for t in T.listed(True):
        assert f'id="{t.name}"' in page
    assert "<span class=req>required</span>" in page or "Arguments" in page
    assert "GET /v2/deals" in page


def test_terms_and_privacy_are_owner_approved_and_privacy_names_what_is_kept():
    """(owner, 2026-12-15) no draft banner."""
    out = _build()
    for name in ("terms.html", "privacy.html"):
        page = _read(out, name)
        assert "Draft" not in page and "(draft)" not in page and f"Version {d.LEGAL_VERSION}" in page
    assert "(draft)" not in _read(out, "llms.txt")
    p = _read(out, "privacy.html")
    for words in ("rounded to two decimal", "one-way hash", "held in memory only", "Cloudflare", "30 days old",
                  "daily maintenance job"):
        assert words in p
    assert "by hand" not in p


def test_privacy_discloses_the_map_script_location_and_tile_provider():
    """The /nyc map runs a script (2026-12-15): the page must no longer say the site runs none, must say the visitor's
    position stays in the browser, and must name the tile provider that sees IP addresses."""
    p = re.sub(r"\s+", " ", _read(_build(), "privacy.html"))
    assert "runs no scripts" not in p
    for words in ("One page runs a script: the NYC deals map", "The other pages run none",
                  "your position is used only in your browser", "It is not sent to us or to anyone else",
                  "it is not stored, not even in your browser's own storage", "The map keeps no settings and no history",
                  "OpenFreeMap", "tiles.openfreemap.org", "sees your IP address", "your position itself is not sent",
                  "https://openfreemap.org/privacy/", "sets no cookies", "no analytics of its own"):
        assert words in p, words
    assert 'id=map' in p and 'href="#map"' in p              # the "who else sees requests" list points at it


def test_privacy_states_the_location_line_and_the_sale_choices():
    """an internal legal note (not published): location is never sold; nothing is sold today; statistics are de-identified
    with the three commitments state laws ask for; a future sale of account data comes with opt-out / opt-in."""
    p = re.sub(r"\s+", " ", _read(_build(), "privacy.html"))
    for words in ("We never sell precise location", "trail of places", "Today we do not sell or share personal information",
                  "aggregated and de-identified", "not to try to re-identify", "must agree by contract",
                  "Do Not Sell or Share My Personal Information", "Global Privacy Control", "nothing is ticked for you",
                  "under 18", "no time finer than the day", "90 days", "An assistant's answer on its own is not your consent",
                  "AI assistant platform", "1,750 feet",
                  # owner decisions, 2026-12-15: opt-in only, home state only, no brokers, the one-action consent
                  "Only with your opt-in", "home US state", "Not to data brokers", 'single "I consent" action',
                  'single "No thanks" action', "same prominence", "from the link in any email",
                  "never as part of a general", "notify every buyer", "de-identify or aggregate it",
                  "Aggregated and de-identified data already derived", "aged 21 or older"):
        assert words in p, words
    assert "metropolitan" not in p            # the only place on an individual record is the home state
    # the old blanket promise would now be untrue of the statistics, and "anonymous" is a claim we do not make
    assert "We do not sell data" not in p and "anonym" not in p.lower()


def test_terms_cover_the_company_protections_and_leave_the_state_to_the_owner():
    t = re.sub(r"\s+", " ", _read(_build(), "terms.html"))
    for words in ("as is", "Limit of liability", "US$100", "binding arbitration", "No class actions", "small claims",
                  "opt out", "within 30 days", "Federal Arbitration Act", "Copy the dataset", "train, fine-tune",
                  "Usage data and statistics are ours", "never sell precise location", "Accounts",
                  "at least 30 days before it applies", "Always check with the venue", "honest reviews"):
        assert words in t, words
    assert d.GOVERNING_STATE == "California" and "The laws of California" in t
    for words in ("Civil Code section 1668", "Consumers Legal Remedies Act", "Public injunctions",
                  "California does not", "aged 21 or older", "drink responsibly"):   # the California carve-outs
        assert words in t, words
    assert d.LEGAL_VERSION in t


def test_effective_date_is_the_deploy_date():
    """Only data received from the effective date on may be sold; the date is set once, in the deploy commit."""
    old = d.LEGAL_EFFECTIVE
    try:
        d.LEGAL_EFFECTIVE = ""
        assert "in effect from the day this version was first published" in re.sub(r"\s+", " ", _read(_build(), "privacy.html"))
        d.LEGAL_EFFECTIVE = "2027-01-02"
        p = re.sub(r"\s+", " ", _read(_build(), "privacy.html"))
        assert "in effect from 2027-01-02" in p and "effective date of this version (2027-01-02)" in p
        assert "in effect from 2027-01-02" in _read(_build(), "terms.html")
    finally:
        d.LEGAL_EFFECTIVE = old
    # one date for the pages and the data code: dealfinder/policy.py. Once the market-data bank is merged, its gate
    # must be this date and no other (a second literal could let rows from before the pages went live be sold)
    from dealfinder import policy
    assert d.LEGAL_EFFECTIVE == policy.POLICY_EFFECTIVE and d.LEGAL_VERSION == policy.POLICY_VERSION
    try:
        from dealfinder.atlas import market
    except ImportError:
        market = None
    if market is not None:
        assert market.POLICY_EFFECTIVE == policy.POLICY_EFFECTIVE


def test_privacy_describes_the_demand_record_and_its_retention():
    """The market-data bank (dealfinder/atlas/market.py): hour, 0.02-degree square, kind, count, coverage, policy
    version; rows 24 months, aggregates without limit; small cells withheld (the export does not merge them)."""
    p = re.sub(r"\s+", " ", _read(_build(), "privacy.html"))
    for words in ("A demand record", "never the minute", "grid square of 0.02 degrees", "ties one record to another",
                  "Demand records are kept for up to 24 months", "may be kept without a time limit", "is withheld",
                  "From the effective date only"):
        assert words in p, words
    assert "or merge" not in p


def test_coverage_skips_bounding_boxes_and_states_recall():
    page = _read(_build(), "coverage.html")
    assert "New York, NY" in page and "bbox" not in page
    assert d.MEASURED["nyc"] in page


def test_robots_allows_all_and_points_to_the_sitemap():
    out = _build()
    r = _read(out, "robots.txt")
    assert "Disallow" not in r and "User-agent: *\nAllow: /" in r and f"Sitemap: {d.SITE}/sitemap.xml" in r
    s = _read(out, "sitemap.xml")
    assert f"<loc>{d.SITE}/quickstart</loc>" in s and f"<loc>{d.SITE}/bot</loc>" in s


def test_llms_txt_follows_the_format_and_full_text_has_every_page():
    out = _build()
    t = _read(out, "llms.txt")
    assert t.startswith("# Deals API\n\n> ") and "## Docs" in t and "## Optional" in t
    full = _read(out, "llms-full.txt")
    for path in ("/quickstart", "/reference", "/privacy"):
        assert f"<!-- {d.SITE}{path} -->" in full
    assert "claude mcp add --transport http deals https://api.dealsapi.dev/mcp" in full


def test_no_personal_or_secret_material_in_output():
    out = _build()
    for root, _dirs, names in os.walk(out):
        for name in names:
            if name.endswith((".png", ".woff2")):
                continue
            text = _read(root, name)
            assert "/Users/" not in text and "BEGIN PRIVATE" not in text and "Bearer " not in text, name


def test_trim_example_keeps_two_deals_and_says_how_many_more():
    ans = {"say": "x", "deals": [{"id": i} for i in range(5)], "trace": {"ms": 3, "read": {}}, "next": {"a": 1}}
    t = d.trim_example(ans)
    assert t["deals"][:2] == [{"id": 0}, {"id": 1}] and t["deals"][2] == "... 3 more rows"
    assert t["trace"] == {"ms": 3}


def test_worker_sets_security_headers_and_keeps_the_directory_headers():
    with open(os.path.join(REPO, "site", "worker.js")) as f:
        js = f.read()
    for h in ("Strict-Transport-Security", "X-Content-Type-Options", "Content-Security-Policy",
              "frame-ancestors 'none'", "X-Frame-Options", "Referrer-Policy", "DIRECTORY_HEADERS"):
        assert h in js
    assert "script-src" not in js.split("const CSP =")[1].split(";\n")[0]   # default-src 'none' covers script
    assert "font-src 'self'" in js.split("const CSP =")[1].split(";\n")[0]   # the self-hosted fonts load everywhere


def test_only_the_map_page_runs_script_and_only_from_this_origin():
    with open(os.path.join(REPO, "site", "worker.js")) as f:
        js = f.read()
    csp_map = js.split("const CSP_MAP =")[1].split(";\n")[0]
    assert "script-src 'self';" in csp_map and "unsafe-inline" not in csp_map and "unsafe-eval" not in csp_map
    assert "connect-src 'self' ${TILES}" in csp_map and 'const TILES = "https://tiles.openfreemap.org";' in js
    assert "tile.openstreetmap.org" not in js                      # OSMF's tile policy rules out this use
    assert 'new Set(["/nyc", "/nyc/", "/nyc.html"])' in js           # the map page, and nothing else
    assert 'const MAP_WORKER = "/assets/maplibre-gl-worker.mjs"' in js   # a worker runs under its own CSP
    assert 'replace("geolocation=()", "geolocation=(self)")' in js and "if (mapped)" in js


def test_shared_assets_are_copied_and_self_hosted():
    out = _build()
    for name in ("assets/maplibre-gl-6.20.0.mjs", "assets/maplibre-gl-worker.mjs", "assets/maplibre-gl-6.20.0.css",
                 "assets/map.js", "assets/map.css", "assets/fonts/big-shoulders.woff2",
                 "assets/fonts/instrument-sans.woff2", "assets/LICENSE-maplibre.txt", "assets/fonts/OFL-big-shoulders.txt"):
        assert os.path.getsize(os.path.join(out, name)) > 0, name
        assert os.path.getsize(os.path.join(out, name)) < 25 * 1024 * 1024, name       # Workers' per-file cap
    css = _read(out, "style.css")
    assert "url(/assets/fonts/big-shoulders.woff2)" in css and "fonts.googleapis" not in css and "@import" not in css
    js = _read(os.path.join(out, "assets"), "map.js")
    hosts = set(re.findall(r"https://([a-z0-9.-]+)", js))
    # the map script fetches only from this origin and the tile host; the other hosts are attribution links
    fetched = set(re.findall(r'fetch\("(https://[^"/]+)', js)) | set(re.findall(r'const STYLE_URL = "(https://[^"/]+)', js))
    assert fetched == {"https://tiles.openfreemap.org"}, fetched
    for bad in ("localStorage", "sessionStorage", "document.cookie", "sendBeacon", "XMLHttpRequest", "indexedDB"):
        assert bad not in js, bad                                  # the position is never stored or sent
    assert not any("google" in h for h in hosts)


def test_terms_change_is_under_notice_until_its_date():
    """Terms section 14: a change that adds to a user's duties is posted on /terms and in /llms.txt at least
    policy.TERMS_NOTICE_DAYS days before it applies. Until policy.TERMS_NEXT_EFFECTIVE the wording in force stays, beside
    the notice and the wording to come; from that day a build prints the new wording alone. /privacy keeps its own dates."""
    from datetime import date, timedelta
    from dealfinder import policy, web
    eff, ver = date.fromisoformat(policy.TERMS_NEXT_EFFECTIVE), date.fromisoformat(policy.TERMS_NEXT_VERSION)
    assert (eff - ver).days >= policy.TERMS_NOTICE_DAYS and policy.TERMS_NEXT_EFFECTIVE > policy.POLICY_EFFECTIVE
    flat = lambda x: re.sub(r"\s+", " ", x)
    new, old = flat(d.TERMS_SHOW_NEW), flat(d.TERMS_SHOW_OLD)
    before = {"built": f"{eff - timedelta(days=1)} 23:59 UTC"}
    t = flat(d.page_terms(before)[4])
    assert f"Version {d.LEGAL_VERSION}, in effect from" in t and "id=notice" in t and old in t and new in t
    assert f"From {eff}, this point will read:" in t and f"From {eff}, added:" in t and flat(d.TERMS_PLAIN_NEW) in t
    assert f"at least {policy.TERMS_NOTICE_DAYS} days before it applies" in t
    assert f"Terms notice: from {eff}" in d.llms_txt(before["built"]) and "/terms#notice" in d.llms_txt(before["built"])
    on = {"built": f"{eff} 00:00 UTC"}
    t = flat(d.page_terms(on)[4])
    assert f"Version {ver}, in effect from {eff}." in t and "id=notice" not in t and old not in t and new in t
    assert "From " + str(eff) not in t and flat(d.TERMS_PLAIN_NEW) in t and "Always check with the venue" in t
    assert "Terms notice" not in d.llms_txt(on["built"])
    assert f"Version {d.LEGAL_VERSION}, in effect from {d.LEGAL_EFFECTIVE}" in flat(d.page_privacy(on)[4])
    # the fields the clause names are the answer's own, as the API's guide documents them
    for f in ("`tier`", "`trust`", "`when.status`", "`when.hedged", "`stated`", "`unconfirmed`", "`conditional`"):
        assert f in web.LLMS, f
    for f in ("tier", "trust", "when.status", "when.hedged", "when.text"):
        assert f"<code>{f}</code>" in new, f
    assert "last_checked" in web.LLMS and "guaranteed by us or by the venue" in new


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
    print("ok test_devsite")
