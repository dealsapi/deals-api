"""dealsapi.dev search plumbing (dealfinder/seo.py): honest lastmod, IndexNow queue and ping, share image, 404 page.
Offline: the build reads the in-repo tool registry; the IndexNow ping uses a fake HTTP function."""
import _nomodel  # noqa: F401  first: no test reaches a model (tests/_nomodel.py)
import json
import os
import re
import struct
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from dealfinder import devsite as d  # noqa: E402
from dealfinder import seo  # noqa: E402
from dealfinder import tools as T  # noqa: E402

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
COVERAGE = {"at": "2026-12-15T15:40:10+00:00", "areas_onboarded": 2,
            "national": {"venues": 1000, "map_pct_of_us": 1.0, "us_venues_est": 100000, "with_site": 800,
                         "screened": 300, "independent_with_site": 600, "screened_pct": 50.0, "with_deals": 90,
                         "deals_read_7d_pct": 93.0},
            "areas": [{"area": "New York, NY", "venues": 700, "with_site": 600, "screened_pct": 99.2,
                       "with_deals": 80, "status": "partial"}]}


def _inp(built: str, with_deals: int = 90, extra=None) -> dict:
    cov = json.loads(json.dumps(COVERAGE))
    cov["national"]["with_deals"] = with_deals
    inp = {"tools": T.tools_json(True, d.API), "openapi": {"openapi": "3.1.0", "paths": {}},
           "example": {"say": "Two deals", "deals": []}, "coverage": cov, "built": built}
    if extra:
        inp.update(extra)
    return inp


def _sitemap(out: str) -> dict:
    with open(os.path.join(out, "sitemap.xml")) as f:
        return dict(re.findall(r"<loc>https://dealsapi\.dev([^<]*)</loc><lastmod>([^<]+)</lastmod>", f.read()))


def _read(out, name):
    with open(os.path.join(out, name)) as f:
        return f.read()


def _hub(now: str, rows: str) -> tuple:
    body = (f'<h1>NYC</h1><p>As of <time datetime="{now}">{now}</time>.</p><p>It was built {now} New York time from '
            f"deals.</p>{rows}")
    return ("/nyc", "nyc.html", "NYC", "NYC deals", body, None)


def test_lastmod_stays_while_content_is_unchanged_and_moves_when_it_changes():
    out = tempfile.mkdtemp()
    d.write_pages(out, _inp("2026-12-14 11:00 UTC", extra={"extra_pages": [_hub("Mon 7:00", "<p>a</p>")]}))
    first = _sitemap(out)
    assert first["/terms"] == first["/nyc"] == first["/quickstart"] == "2026-12-14"
    # next day: same docs, new build time and "as of" stamps, new coverage numbers on the home page, new NYC rows
    d.write_pages(out, _inp("2026-12-15 11:00 UTC", with_deals=95,
                            extra={"extra_pages": [_hub("Tue 7:00", "<p>b</p>")]}))
    second = _sitemap(out)
    assert second["/terms"] == second["/quickstart"] == second["/reference"] == "2026-12-14", second
    assert second["/"] == "2026-12-15" and second["/coverage"] == "2026-12-15"   # coverage numbers changed
    assert second["/nyc"] == "2026-12-15"
    # a third build where only the timestamps move: nothing changes
    d.write_pages(out, _inp("2026-12-16 11:00 UTC", with_deals=95,
                            extra={"extra_pages": [_hub("Wed 7:00", "<p>b</p>")]}))
    third = _sitemap(out)
    assert third["/nyc"] == "2026-12-15" and third["/terms"] == "2026-12-14", third


def test_indexnow_queue_holds_changed_and_removed_urls_only():
    out = tempfile.mkdtemp()
    d.write_pages(out, _inp("2026-12-14 11:00 UTC", extra={"extra_pages": [_hub("a", "x"),
                                                                           ("/nyc/soho", "nyc/soho.html", "S", "S",
                                                                            "<p>s</p>", None)]}))
    st = seo.load_state(out)
    assert f"{d.SITE}/terms" in st["pending"] and f"{d.SITE}/nyc/soho" in st["pending"]   # first build: everything
    st["pending"] = []
    seo.save_state(out, st)
    d.write_pages(out, _inp("2026-12-15 11:00 UTC", extra={"extra_pages": [_hub("b", "y")]}))
    pend = seo.load_state(out)["pending"]
    assert f"{d.SITE}/nyc" in pend and f"{d.SITE}/nyc/soho" in pend, pend        # changed, and gone
    assert f"{d.SITE}/terms" not in pend and f"{d.SITE}/quickstart" not in pend


def test_key_file_is_written_and_stable():
    out = tempfile.mkdtemp()
    d.write_pages(out, _inp("2026-12-14 11:00 UTC"))
    key = seo.load_state(out)["key"]
    assert re.fullmatch(r"[0-9a-f]{32}", key) and _read(out, f"{key}.txt") == key
    d.write_pages(out, _inp("2026-12-15 11:00 UTC"))
    assert seo.load_state(out)["key"] == key


def test_indexnow_ping_checks_the_key_file_then_posts_and_clears():
    out = tempfile.mkdtemp()
    d.write_pages(out, _inp("2026-12-14 11:00 UTC"))
    st = seo.load_state(out)
    calls = []

    def fake(url, data=None, timeout=20):
        calls.append((url, data))
        if data is None:
            return 200, st["key"].encode()
        return 202, b""

    r = seo.indexnow(out, http=fake)
    assert r["status"] == 202 and r["sent"] == len(st["pending"]) > 5
    assert calls[0][0] == f"{d.SITE}/{st['key']}.txt" and calls[1][0] == seo.INDEXNOW
    body = json.loads(calls[1][1])
    assert body["host"] == "dealsapi.dev" and body["key"] == st["key"]
    assert body["keyLocation"] == f"{d.SITE}/{st['key']}.txt"
    assert all(u.startswith(d.SITE + "/") for u in body["urlList"])
    assert seo.load_state(out)["pending"] == []
    assert seo.indexnow(out, http=fake)["note"] == "nothing changed"


def test_indexnow_keeps_the_queue_when_the_key_is_not_live_or_the_engine_refuses():
    out = tempfile.mkdtemp()
    d.write_pages(out, _inp("2026-12-14 11:00 UTC"))
    n = len(seo.load_state(out)["pending"])
    r = seo.indexnow(out, http=lambda url, data=None, timeout=20: (404, b"not found"))
    assert r["sent"] == 0 and len(seo.load_state(out)["pending"]) == n
    key = seo.load_state(out)["key"]
    r = seo.indexnow(out, http=lambda url, data=None, timeout=20: (200, key.encode()) if data is None else (429, b""))
    assert r["status"] == 429 and len(seo.load_state(out)["pending"]) == n
    assert seo.indexnow(out, dry_run=True)["would_send"] == n


def test_pages_carry_open_graph_image_and_large_card():
    out = tempfile.mkdtemp()
    d.write_pages(out, _inp("2026-12-14 11:00 UTC"))
    for name in ("index.html", "quickstart.html", "privacy.html"):
        page = _read(out, name)
        for tag in ('property="og:title"', 'property="og:description"', 'property="og:url"', 'property="og:type"',
                    f'property="og:image" content="{d.SITE}/og.png"', 'property="og:image:alt"',
                    'name="twitter:card" content="summary_large_image"'):
            assert tag in page, (name, tag)
    with open(os.path.join(out, "og.png"), "rb") as f:
        head = f.read(24)
    assert head[:8] == b"\x89PNG\r\n\x1a\n" and struct.unpack(">II", head[16:24]) == (1200, 630)
    assert os.path.getsize(os.path.join(out, "og.png")) < 1_000_000                # X: under 5 MB; keep it light


def test_404_is_noindex_without_canonical_and_links_on():
    out = tempfile.mkdtemp()
    d.write_pages(out, _inp("2026-12-14 11:00 UTC"))
    page = _read(out, "404.html")
    assert '<meta name="robots" content="noindex">' in page
    assert 'rel="canonical"' not in page and 'og:url' not in page
    assert 'href="/nyc"' in page and 'href="/quickstart"' in page
    assert "/404" not in _sitemap(out)
    with open(os.path.join(REPO, "site", "wrangler.jsonc")) as f:
        assert '"not_found_handling": "404-page"' in f.read()                     # served with status 404


def test_article_jsonld_carries_date_author_and_image():
    out = tempfile.mkdtemp()
    d.write_pages(out, _inp("2026-12-14 11:00 UTC"))
    for name in ("quickstart.html", "reference.html"):
        blocks = [json.loads(b) for b in re.findall(r'<script type="application/ld\+json">(.*?)</script>',
                                                    _read(out, name))]
        art = [b for b in blocks if b["@type"] == "TechArticle"][0]
        assert art["dateModified"] == "2026-12-14" and art["headline"] and art["image"] == d.SITE + "/og.png"
        assert art["author"]["name"] and art["publisher"]["name"] == d.ORG and art["mainEntityOfPage"]


def test_robots_points_to_sitemap_and_sitemap_is_valid_xml():
    import xml.etree.ElementTree as ET
    out = tempfile.mkdtemp()
    d.write_pages(out, _inp("2026-12-14 11:00 UTC"))
    assert f"Sitemap: {d.SITE}/sitemap.xml" in _read(out, "robots.txt")
    root = ET.fromstring(_read(out, "sitemap.xml"))
    locs = [u[0].text for u in root]
    assert len(locs) == len(set(locs)) and all(re.fullmatch(r"\d{4}-\d{2}-\d{2}", u[1].text) for u in root)


def test_normalise_drops_only_build_stamps():
    a = seo.digest('<p>As of <time datetime="1">Mon</time>. Built 2026-12-14 11:00 UTC.</p><td>$5</td>',
                   ["2026-12-14 11:00 UTC"])
    b = seo.digest('<p>As of <time datetime="2">Tue</time>. Built 2026-12-15 11:00 UTC.</p><td>$5</td>',
                   ["2026-12-15 11:00 UTC"])
    c = seo.digest('<p>As of <time datetime="2">Tue</time>. Built 2026-12-15 11:00 UTC.</p><td>$6</td>',
                   ["2026-12-15 11:00 UTC"])
    assert a == b != c


def test_deploy_script_pings_after_a_good_deploy_only():
    with open(os.path.join(REPO, "ops", "site-deploy.sh")) as f:
        sh = f.read()
    i, j = sh.index("wrangler.sh\" deploy"), sh.index("dealfinder.seo indexnow")
    assert i < j and 'SITE_INDEXNOW:-1' in sh and '[[ "$code" == 200 ]] || exit 1' in sh[i:j]
    assert sh.index("SITE_DEPLOY_DRY_RUN") < i                                      # a dry run never pings


def test_state_and_key_stay_out_of_git():
    with open(os.path.join(REPO, ".gitignore")) as f:
        assert "data/bot-site.seo.json*" in f.read()


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
    print("ok")
