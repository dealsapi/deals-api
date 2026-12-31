"""dealsapi.dev developer site (dealfinder/devsite.py): offline build from the in-repo tool registry, no network."""
import _nomodel  # noqa: F401  first: no test reaches a model (tests/_nomodel.py)
import html
import json
import os
import re
import sys
import tempfile
from pathlib import Path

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


def _worker_js():
    """site/worker.js with headers.json written into it: node runs it from the command line, where it has no folder."""
    js = Path(REPO, "site", "worker.js").read_text()
    return js.replace('import HEADERS from "./headers.json";', f"const HEADERS = {Path(REPO, 'site', 'headers.json').read_text()};")


def _read(out, name):
    with open(os.path.join(out, name)) as f:
        return f.read()


def test_invite_to_write_in():
    """(2026-12-21) the owner's invitation: quickstart, every guide and both llms.txt files."""
    from dealfinder import guides, web
    inp = {"built": "2026-12-21", "built_day": "2026-12-21"}
    for fn in [d.page_quickstart, *guides.PAGES]:
        body = fn(dict(inp))[4]
        assert "Building something with this?" in body and "mailto:hello@dealsapi.dev" in body, body[:80]
    assert d.INVITE.format(email=d.HELLO) in d.llms_txt("")
    assert d.INVITE.format(email="{HELLO}") in " ".join(web.LLMS.split())     # filled in when served


def test_home_links_the_topic_pages_it_is_given():
    topics = [("Lunch specials", [("/nyc/lunch-specials", "NYC"), ("/ca/x/lunch-specials", "X")]), ("Kids eat free", [])]
    got = d.hungry_html([("/nyc", "New York City")], topics)
    assert re.findall(r'href="([^"]+)"', got) == ["/nyc", "/cities", "/nyc/lunch-specials", "/ca/x/lunch-specials"], got
    assert "Kids eat free" not in got                                  # no page, no line


def test_one_public_name():
    out = _build()
    for root, _, files in os.walk(out):
        for f in files:
            if f.endswith((".html", ".txt", ".json", ".md")):
                text = re.sub(r"<!--.*?-->|python3? -m \S+", "", _read(root, f), flags=re.S)
                assert not re.search(r"dealfinder(?!-(live|atlas))", text, re.I), f


def test_every_page_and_document_is_written():
    out = _build()
    for name in ("index.html", "quickstart.html", "reference.html", "coverage.html", "limits.html", "data.html",
                 "terms.html", "privacy.html", "404.html", "style.css", "icon.svg", "icon-512.png", "tools.json", "openapi.json", "llms.txt",
                 "llms-full.txt", "sitemap.xml", "robots.txt"):
        assert os.path.getsize(os.path.join(out, name)) > 0, name


def test_pages_run_only_the_theme_script_and_carry_canonical_and_description():
    out = _build()
    for name, path in (("index.html", "/"), ("quickstart.html", "/quickstart"), ("privacy.html", "/privacy")):
        page = _read(out, name)
        scripts = re.findall(r"<script([^>]*)>", page)
        assert [s for s in scripts if 'type="application/ld+json"' not in s] == [' src="/assets/theme.js"'], name
        assert f'<link rel="canonical" href="{d.SITE}{path}">' in page
        assert '<meta name="description"' in page and "<title>" in page
        assert "style=" not in page and "<style" not in page   # CSP style-src 'self' only


def test_the_home_page_is_short_and_its_full_answer_is_one_closed_line():
    """Closed, never hidden: the example is in the HTML of the one page everyone gets, and in llms-full.txt."""
    out = _build()
    page, full = _read(out, "index.html"), _read(out, "llms-full.txt")
    shut = re.findall(r"<details><summary>See a full answer \(JSON\)</summary>(.*?)</details>", page, re.S)
    assert len(shut) == 1 and page.count("<details") == 1 and "&quot;say&quot;" in shut[0]
    assert page.index("<h2>Try it</h2>") < page.index("<details>") < page.index("<h2>What you get</h2>") < page.index("<h2>Where it works</h2>")
    assert re.findall(r"<h2>(.*?)</h2>", page[:page.index("</main>")])[:3] == ["Try it", "What you get", "Where it works"]
    home = full[full.index(f"<!-- {d.SITE}/ -->"):full.index(f"<!-- {d.SITE}/quickstart -->")]
    assert '"say":' in home and "See a full answer (JSON)" in home
    words = d.INVITE.split("?")[0]
    assert words not in page and words in _read(out, "quickstart.html") and words in _read(out, "llms.txt")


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
    """The city maps and the home page run a script: the page must no longer say the site runs none, must say where
    the visitor's position stays in the browser and where it is sent (owner's wording, 2026-12-22), and must name the tile provider that sees IP addresses."""
    p = re.sub(r"\s+", " ", _read(_build(), "privacy.html"))
    assert "runs no scripts" not in p
    for words in ("The home page and the city map pages run a script for the map and search", "script for the \"Dark mode\" setting", "is not sent to us",
                  "On the city maps, your position is used only in your browser. It is not sent to us.",
                  'only when you press "Use my location"', "for the searches you make there until you type a place or close the page", "The home page doesn't store it",
                  "the link contains the spot you searched from",
                  "with the position rounded", "The map keeps no settings and no history",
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


def test_legal_pages_say_how_we_earn_and_what_restaurants_get():
    """(2026-12-22) our emails to venues link to /terms#restaurants: every claim in them must be in that section."""
    flat = lambda x: re.sub(r"\s+", " ", x)  # noqa: E731
    out = _build()
    t = flat(_read(out, "terms.html"))
    sec = t.split("id=restaurants>")[1].split("<h2")[0]
    for words in ("The listing is free.", "Nobody can pay to be listed", "with a link to your own page",
                  "We may later charge others for the deal data", "do not promise to list them", "we stop for good", "A general rule stops us too",  'Reply "stop"', "robots.txt",
                  "take down a deal or your whole listing", d.SUPPORT):
        assert words in sec, words
    assert "stays free" not in t and "by hand" not in sec
    # /terms and /privacy name the same things we may sell
    assert "records of single requests with the position removed" in t
    assert "id=money" in t and "Today we make none" in t and "no paid placement" in t and "Open licences come first" in t
    p = flat(_read(out, "privacy.html"))
    for words in ("Our list: " + d._assistants(), "by a link that carries one of our assistant tags (such as <code>ref=llms-txt</code>)", "under contract",  "private storage at Cloudflare", "Google mailbox", "Anthropic"):
        assert words in p, words
    for wrong in ("We keep the store on equipment we control", "a fragment of the failed request",
                  "nothing from which a profile", "nothing in it ties", "assistant we know"):
        assert wrong not in p, wrong
    assert "from which the position has been removed" in p
    assert 'href="/terms#restaurants"' in _read(out, "data.html")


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
    # a deploy that slips is one edit: no page source types the date again
    assert policy.POLICY_VERSION == policy.CORRECTION_DATE == policy.POLICY_EFFECTIVE < policy.TERMS_NEXT_VERSION
    root = Path(d.__file__).resolve().parents[1]
    for f in ("dealfinder/devsite.py", "dealfinder/legaltext.py", "dealfinder/webbotauth.py", "dealfinder/web.py", "docs/bot/index.html"):
        # (other events of that day may be named: only a version or an effective date may not be typed)
        assert not re.search(rf"(?i)(?:version|effect)[^\n]{{0,40}}{policy.POLICY_EFFECTIVE}", (root / f).read_text()), f


def test_page_texts_are_not_published_or_sold():
    """/bot and /terms#restaurants say so: no public type or link holds a page's text, and the one export has no page."""
    from dealfinder.atlas import market, objects
    assert not {"PageSnapshot", "PageRead"} & set(objects.PUBLIC_TYPES)
    assert not {"url", "text", "quote", "hash"} & set(market.FIELDS)


def test_privacy_describes_the_demand_record_and_its_retention():
    """The market-data bank (dealfinder/atlas/market.py): hour, 0.02-degree square, kind, count, coverage, policy
    version; rows 24 months, aggregates without limit; small cells withheld (the export does not merge them)."""
    p = re.sub(r"\s+", " ", _read(_build(), "privacy.html"))
    for words in ("A demand record", "never the minute", "grid square of 0.02 degrees", "ties one record to another",
                  "Demand records are kept for up to 24 months", "may be kept without a time limit", "is withheld",
                  "From the effective date only"):
        assert words in p, words
    assert "or merge" not in p


def test_coverage_skips_bounding_boxes_and_public_pages_publish_no_miss_rate():
    page = _read(_build(), "coverage.html")
    assert "New York, NY" in page and "bbox" not in page
    for p in ("index.html", "coverage.html", "llms.txt", "llms-full.txt"):
        text = _read(_build(), p).lower()
        assert not [w for w in ("blind test", "not complete", "recall", "does not mean there") if w in text], p


def test_robots_allows_all_and_points_to_the_sitemap():
    out = _build()
    r = _read(out, "robots.txt")
    assert "Disallow" not in r and "User-agent: *\nAllow: /" in r and f"Sitemap: {d.SITE}/sitemap.xml" in r
    s = _read(out, "sitemap.xml")
    assert f"<loc>{d.SITE}/quickstart</loc>" in s and f"<loc>{d.SITE}/bot</loc>" in s


def test_the_discovery_files_name_only_what_we_run():
    """RFC 9727 and the AI Catalog with the MCP Server Card (SEP-2127): valid, and the same facts as the registry entry."""
    out = _build()
    cat = json.loads(_read(out, ".well-known/api-catalog"))["linkset"]
    assert [c["anchor"] for c in cat] == [d.API + "/v2/deals", d.MCP_URL]
    assert cat[0]["service-desc"][0]["href"] == d.API + "/openapi.json"
    entry, = json.loads(_read(out, d.AI_CATALOG[1:]))["entries"]
    card, reg = entry["data"], json.loads(Path(REPO, "site", "mcp-registry", "server.json").read_text())
    assert entry["type"] == "application/mcp-server-card+json" and card["remotes"][0]["url"] == d.MCP_URL + "/ai-catalog"
    assert {k: v for k, v in card.items() if k not in ("$schema", "remotes")} == \
        {k: v for k, v in reg.items() if k not in ("$schema", "remotes")}
    assert len(card["description"]) <= 100 and "tools" not in card            # the card's schema; tools come from the server
    robots = _read(out, "robots.txt")
    assert robots.count("\nAllow: /\nContent-Signal: search=yes, ai-input=yes\n") == 2 and "ai-train" not in robots


def test_the_favicon_is_the_logo_for_both_hosts():
    from dealfinder.atlas import webapp
    ico = Path(_build(), "favicon.ico").read_bytes()
    assert ico == (webapp.STATIC / "favicon.ico").read_bytes() and ico[:4] == b"\0\0\1\0"
    assert Path(REPO, "site", "brand", "icon-32.png").read_bytes() in ico                                    # not a second drawing
    assert Path(REPO, "site", "brand", "icon.svg").read_bytes() == (webapp.STATIC / "icon.svg").read_bytes()


def test_every_page_has_a_markdown_copy_with_the_same_words():
    out = _build()
    pages = [re.sub(r"^/$", "/index", p) for p in re.findall(rf"<loc>{d.SITE}(/[^<]*)</loc>", _read(out, "sitemap.xml"))]
    for p in pages:
        if p != "/bot":                                     # webbotauth's page: no copy, the HTML answers
            md = _read(out, p[1:] + ".md")
            assert "OpenStreetMap contributors" in md and "<" not in md.split("```")[0], p
            assert html.unescape(re.search(r"<h1[^>]*>([^<]+)", _read(out, p[1:] + ".html"))[1]).strip() in md, p


def test_the_worker_serves_markdown_on_request_and_names_the_catalogs():
    import shutil
    import subprocess
    if not shutil.which("node"):
        return
    js = _worker_js()
    js += """
const have = { "/": "text/html", "/nyc": "text/html", "/bot": "text/html", "/index.md": "text/markdown", "/nyc.md": "text/markdown" };
const ASSETS = { fetch: async (r) => { const t = have[new URL(r.url).pathname];
  return new Response("x", { status: t ? 200 : 404, headers: { "Content-Type": t || "text/html" } }); } };
const MD = "text/markdown, text/html, */*";
for (const [p, accept] of [["/", "text/html"], ["/", MD], ["/nyc/", MD], ["/nyc.md", "*/*"], ["/bot", MD], ["/nope", MD],
    ["/nyc", "TEXT/Markdown"], ["/nyc", "text/markdown;q=0"], ["/nyc", "text/markdown; Q=0.0, */*"], ["/nyc", "text/html, text/markdown;q=0.5"],
    ["/nyc", "text/html;q=0.5, text/markdown"]]) {
  const r = await worker.fetch(new Request("https://dealsapi.dev" + p, { headers: { Accept: accept } }), { ASSETS });
  const link = r.headers.get("Link") || "";
  console.log([p, r.status, r.headers.get("Content-Type"), r.headers.get("Vary") || "-", link.includes('rel="api-catalog"'),
               (/<([^>]*)>; rel="canonical"/.exec(link) || [])[1] || "-"].join(" | "));
}"""
    got = subprocess.run(["node", "--input-type=module", "-e", js.replace("export default {", "const worker = {")],
                         capture_output=True, text=True, timeout=30)
    md, page = "text/markdown; charset=utf-8 | Accept | true", "text/html; charset=utf-8 | Accept | true | -"
    assert got.stdout.splitlines() == [
        f"/ | 200 | {page}", f"/ | 200 | {md} | https://dealsapi.dev/", f"/nyc/ | 200 | {md} | https://dealsapi.dev/nyc",
        f"/nyc.md | 200 | {md} | https://dealsapi.dev/nyc", f"/bot | 200 | {page}",
        f"/nope | 404 | {page}", f"/nyc | 200 | {md} | https://dealsapi.dev/nyc", *[f"/nyc | 200 | {page}"] * 3,
        f"/nyc | 200 | {md} | https://dealsapi.dev/nyc"], got.stdout + got.stderr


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
            if name.endswith((".png", ".jpg", ".woff2", ".ico")):
                continue
            text = _read(root, name)
            assert "/Users/" not in text and "BEGIN PRIVATE" not in text and "Bearer " not in text, name
            if not name.startswith("maplibre-gl"):         # (2026-12-22, the owner) we never call ourselves one
                assert not re.search(r"(?<![.\w])prototype", text, re.I), name


def test_trim_example_keeps_two_deals_and_says_how_many_more():
    ans = {"say": "x", "deals": [{"id": i} for i in range(5)], "trace": {"ms": 3, "read": {}}, "next": {"a": 1}}
    t = d.trim_example(ans)
    assert t["deals"][:2] == [{"id": 0}, {"id": 1}] and t["deals"][2] == "... 3 more rows"
    assert t["trace"] == {"ms": 3}


def test_only_the_pages_run_the_worker_and_every_other_file_has_the_same_headers():
    """(2026-12-23) Worker runs are counted against a spending limit; files served without one are free and stay up past it."""
    import fnmatch
    shared = json.loads(Path(REPO, "site", "headers.json").read_text())
    assert {"Strict-Transport-Security", "X-Content-Type-Options", "X-Frame-Options", "Referrer-Policy"} <= set(shared["security"])
    assert "frame-ancestors 'none'" in shared["csp"] and "font-src 'self'" in shared["csp"]
    assert "script-src" not in shared["csp"]                                 # default-src 'none' covers script
    js = Path(REPO, "site", "worker.js").read_text()
    assert "HEADERS.security" in js and "HEADERS.csp;" in js and "default-src" not in js      # no second copy
    first = json.loads(re.search(r'"run_worker_first": (\[[^\]]*\])', Path(REPO, "site", "wrangler.jsonc").read_text())[1])
    assert first[0] == "/*" and all(x.startswith("!/") for x in first[1:])
    out = _build()
    for root, _dirs, names in os.walk(out):
        for name in names:
            path = "/" + os.path.relpath(os.path.join(root, name), out)
            free = any(fnmatch.fnmatch(path, x[1:]) for x in first[1:])
            assert free == (not path.endswith((".html", ".md"))), path
    from dealfinder import webbotauth
    rules = webbotauth.static_headers()
    for k, v in {**shared["security"], "Content-Security-Policy": shared["csp"]}.items():
        assert f"  {k}: {v}\n" in rules.split("/*.txt\n")[0], k
    assert f"/assets/maplibre-gl-worker.mjs\n  ! Content-Security-Policy\n  Content-Security-Policy: {shared['csp_map']}\n" in rules
    assert all(len(line) < 2000 for line in rules.splitlines())              # Cloudflare's limit for a line


def test_markdown_tables_have_a_header_row_and_one_line_per_row():
    t = d.to_text("<main><p>Before</p><table><thead><tr><th>A</th><th>B</th></tr></thead><tbody><tr><th colspan=2>x</th></tr>"
                  "<tr><td>one<br>two | <a href='/nyc'>l</a></td><td><p>three</p></td></tr></table>After</main>")
    assert t == "Before\n\n| A | B |\n|---|---|\n| x |\n| one two \\| [l](https://dealsapi.dev/nyc) | three |\n\nAfter\n", t


def test_a_page_that_is_gone_sends_people_to_the_page_above_it():
    """A topic or neighborhood page goes when its rows drop below the bar: its links lead to the city page, not a 404."""
    import shutil
    import subprocess
    if not shutil.which("node"):
        return
    js = _worker_js()
    js += """
const have = new Set(["/nyc", "/tx/houston", "/tx/houston/taco-tuesday"]);
const ASSETS = { fetch: async (r) => new Response("x", { status: have.has(new URL(r.url).pathname) ? 200 : 404 }) };
for (const p of ["/tx/houston/taco-tuesday", "/tx/houston/oyster-deals", "/nyc/kids-eat-free/", "/tx/nowhere/oyster-deals",
                 "/nyc/deals.json", "/nope", "/tx/houston/a/b"]) {
  const r = await worker.fetch(new Request("https://dealsapi.dev" + p), { ASSETS });
  console.log(p, r.status, r.headers.get("Location") || "-");
}"""
    got = subprocess.run(["node", "--input-type=module", "-e", js.replace("export default {", "const worker = {")],
                         capture_output=True, text=True, timeout=30)
    assert got.stdout.splitlines() == [
        "/tx/houston/taco-tuesday 200 -", "/tx/houston/oyster-deals 302 https://dealsapi.dev/tx/houston",
        "/nyc/kids-eat-free/ 302 https://dealsapi.dev/nyc", "/tx/nowhere/oyster-deals 404 -", "/nyc/deals.json 404 -",
        "/nope 404 -", "/tx/houston/a/b 404 -"], got.stdout + got.stderr


def test_only_the_map_page_runs_script_and_only_from_this_origin():
    with open(os.path.join(REPO, "site", "worker.js")) as f:
        js = f.read()
    csp_map = json.loads(Path(REPO, "site", "headers.json").read_text())["csp_map"]
    assert "script-src 'self';" in csp_map and "unsafe-inline" not in csp_map and "unsafe-eval" not in csp_map
    assert "connect-src 'self' https://tiles.openfreemap.org;" in csp_map
    assert "tile.openstreetmap.org" not in js + csp_map                      # OSMF's tile policy rules out this use
    from dealfinder import citypages
    listed = json.loads(re.search(r"const MAP_PATHS = new Set\((\[[^\]]*\])", js)[1])
    assert listed == list(citypages.MAPS)                          # the pages with a map, and nothing else
    # the home page: the map's policy plus our own API, for its search and its plain form
    assert 'const HOME = new Set(["/", "/index", "/index.html"])' in js and f'const API = "{d.API}";' in js
    home = js.split("const CSP_HOME =")[1].split(";\n")[0]
    assert home.startswith(" CSP_MAP") and home.count("${API}") == 2 and "https://" not in home
    assert 'replace("geolocation=()", "geolocation=(self)")' in js and "if (mapped)" in js


def test_shared_assets_are_copied_and_self_hosted():
    out = _build()
    for name in ("assets/maplibre-gl-6.20.0.mjs", "assets/maplibre-gl-worker.mjs", "assets/maplibre-gl-6.20.0.css",
                 "assets/map.js", "assets/map.css", "assets/fonts/iosevka-latin.woff2",
                 "assets/fonts/iosevka-latin-700.woff2", "assets/LICENSE-maplibre.txt", "assets/fonts/OFL-iosevka.txt"):
        assert os.path.getsize(os.path.join(out, name)) > 0, name
        assert os.path.getsize(os.path.join(out, name)) < 25 * 1024 * 1024, name       # Workers' per-file cap
    css = _read(out, "style.css")
    assert css and all(os.path.exists(os.path.join(out, u.lstrip("/"))) for u in re.findall(r"url\(([^)]+)\)", css))
    assert "url(/assets/fonts/iosevka-latin.woff2)" in css and "fonts.googleapis" not in css and "@import" not in css
    js = _read(os.path.join(out, "assets"), "map.js")
    hosts = set(re.findall(r"https://([a-z0-9.-]+)", js))
    # the map script fetches only from this origin and the tile host; the other hosts are attribution links
    fetched = set(re.findall(r'fetch\("(https://[^"/]+)', js)) | set(re.findall(r'const STYLE_URL = "(https://[^"/]+)', js))
    assert fetched == {"https://tiles.openfreemap.org"}, fetched
    for bad in ("localStorage", "sessionStorage", "document.cookie", "sendBeacon", "XMLHttpRequest", "indexedDB"):
        assert bad not in js, bad                                  # the position is never stored or sent
    assert not any("google" in h for h in hosts)


def test_the_totals_notice_is_one_text_on_every_page_and_off_until_its_day_is_set():
    from datetime import date
    from unittest import mock
    from dealfinder import growth, policy
    flat = lambda t: re.sub(r"\s+", " ", t)  # noqa: E731

    def pages():
        pr = d.page_privacy({})
        return {"privacy": flat(pr[4]), "description": pr[3], "terms": flat(d.page_terms({})[4]), "llms": flat(d.llms_txt("2027-01-02"))}
    if day := policy.ASK_TOTALS_NOTICE:         # as shipped: a date, and the count starts the notice period later
        assert (date.fromisoformat(policy.ask_totals_start()) - date.fromisoformat(day)).days == policy.PRIVACY_NOTICE_DAYS >= 30
        assert day in pages()["privacy"] and policy.ask_totals_start() in pages()["privacy"]
    with mock.patch.object(policy, "ASK_TOTALS_NOTICE", ""):
        off = pages()
    assert not [k for k, v in off.items() if "what people look for" in v or "esides deals, we keep" in v]
    with mock.patch.object(policy, "ASK_TOTALS_NOTICE", "2027-01-02"):
        on = pages()
    assert all(on[k] != off[k] for k in off)
    for k in ("privacy", "llms"):
        assert "2027-02-01" in on[k] and "2027-01-02" in on[k], k           # 30 days, worked out
    p = on["privacy"]
    assert p.count("id=ask-totals") == 1 and "kept without a time limit" in p and "30-day notice for them" in p
    assert f"fewer than {growth.TOTALS_MIN} counted searches" in p
    assert "We do not sell these totals today. If that changes, this page will say so at least 30 days before, and only totals counted after that are covered." in p
    for k in ("privacy", "terms"):
        assert "menu prices, opening hours, closures and chains' branch lists as their own pages state them" in on[k], k
    assert "We also store your menu prices" in on["terms"]
    assert not [k for k, v in on.items() if "may charge for these" in v or "{{" in v]


def test_terms_change_is_under_notice_until_its_date():
    """Terms section 14: a change that adds to a user's duties is posted on /terms and in /llms.txt at least
    policy.TERMS_NOTICE_DAYS days before it applies. Until policy.TERMS_NEXT_EFFECTIVE the wording in force stays, beside
    the notice and the wording to come; from that day a build prints the new wording alone. /privacy keeps its own dates."""
    from datetime import date, timedelta
    from dealfinder import policy, web
    eff, since = date.fromisoformat(policy.TERMS_NEXT_EFFECTIVE), date.fromisoformat(policy.TERMS_NOTICE_SINCE)
    assert (eff - since).days >= policy.TERMS_NOTICE_DAYS and policy.TERMS_NEXT_EFFECTIVE > policy.POLICY_EFFECTIVE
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
    assert f"Version {policy.TERMS_NEXT_VERSION}, in effect from {eff}." in t and "id=notice" not in t and old not in t and new in t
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
