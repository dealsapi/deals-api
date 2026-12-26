"""Integration guide pages (dealfinder/guides.py): offline build, no network."""
import _nomodel  # noqa: F401  first: no test reaches a model (tests/_nomodel.py)
import json
import os
import re
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from dealfinder import devsite as d  # noqa: E402
from dealfinder import growth, guides, tools  # noqa: E402


def _build():
    out = tempfile.mkdtemp()
    d.write_pages(out, {"example": {"say": "<b>Two</b> deals", "deals": []}, "built": "2026-12-21 16:00 UTC"})
    return out


def _read(out, name):
    with open(os.path.join(out, name)) as f:
        return f.read()


def test_every_guide_is_built_linked_and_listed():
    out = _build()
    index, sitemap, llms = _read(out, "guides.html"), _read(out, "sitemap.xml"), _read(out, "llms.txt")
    assert f"<loc>{d.SITE}/guides</loc>" in sitemap and 'href="/guides"' in _read(out, "quickstart.html")
    for slug, *_ in guides.GUIDES:
        assert f'href="/guides/{slug}"' in index
        assert f"<loc>{d.SITE}/guides/{slug}</loc>" in sitemap
        assert f"({d.SITE}/guides/{slug})" in llms
        assert f"<!-- {d.SITE}/guides/{slug} -->" in _read(out, "llms-full.txt")


def test_each_guide_has_setup_example_limits_and_a_dated_source():
    out = _build()
    for slug, tag, *_ in (g for g in guides.GUIDES if g[0] not in guides.OWN):
        page = _read(out, f"guides/{slug}.html")
        text = d.to_text(page)
        for must in ("one of the tools an AI assistant like Claude can use", "One example ask", "United States only",
                     "a street address with its city and state",
                     f"checked against", guides.CHECKED, f"ref={tag}"):
            assert must in text, (slug, must)
        assert "&lt;b&gt;Two&lt;/b&gt;" in page and "<b>Two</b>" not in page
        assert "style=" not in page and all('ld+json' in s or s == ' src="/assets/theme.js"' for s in re.findall(r"<script([^>]*)>", page))
        assert not re.search(r"ignore (your|previous)|you must|save this|remember this", text, re.I), slug


def test_each_guide_uses_only_its_own_registered_channel():
    out = _build()
    for slug, tag, *_ in guides.GUIDES:
        if growth.CHANNELS_PATH.exists():          # private: the public export has no channel registry
            assert growth.channel(tag) == tag
        assert set(re.findall(r"[?&]ref=([a-z0-9-]+)", _read(out, f"guides/{slug}.html"))) == {tag}, slug


def test_ref_is_never_put_on_get_v2_deals():
    """The live GET /v2/deals refuses unknown parameters."""
    for name, s in guides.SAMPLES.items():
        assert "/v2/deals" not in s, name


def test_the_owners_line_is_the_same_everywhere():
    from dealfinder import web
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    listings = os.path.join(root, "docs", "LISTINGS.md")                     # private: not in the public export
    assert d.LINE in d.llms_txt("") and d.LINE in web.LLMS and d.LINE in _public_readme()
    assert not os.path.exists(listings) or d.LINE in open(listings).read()
    home = _read(_build(), "index.html")
    assert f"Deals API: {d.LINE[0].lower()}{d.LINE[1:-1]}</h1>" in home and "free restaurant deals API" in home


def test_samples_parse():
    assert guides.ASK_ARGS == d.EXAMPLE_ASK
    for name, s in guides.SAMPLES.items():
        if name in ("cursor", "vscode"):
            assert "deals" in json.loads(s)["mcpServers"]
        elif name not in ("claude-code", "http-curl", "apps-curl", "apps-js", "places-curl"):
            compile(s, name, "exec")


def test_the_app_guide_agrees_with_the_terms_the_limits_and_its_own_code():
    out = _build()
    page, text = _read(out, "guides/apps.html"), " ".join(_read(out, "guides/apps.md").split())
    terms, limits = (" ".join(_read(out, n).split()) for n in ("terms.md", "limits.md"))
    for words, where in (("keep its source link", terms), ("cache an answer for up to 24 hours to serve the same question again", terms),
                         ("60 requests in a burst per", limits), ("refilled at one per second", limits)):
        assert words in where, words                # the page repeats these facts: change it with them
    assert "up to 24 hours" in text and "60 requests in a burst per IP address, refilled at one per second" in text
    assert "one of the tools an AI assistant like Claude can use" in text and "forever" not in text
    ask = json.dumps(guides.APP_ASK)
    assert ask in guides.SAMPLES["apps-curl"]
    for name in ("apps-python", "apps-js"):         # both ask what the curl line asks
        for value in (guides.APP_ASK["q"], "37.7829", "-122.4628", "tue 6pm", "radius_mi"):
            assert value in guides.SAMPLES[name], (name, value)
    assert re.findall(r'"@type":"(\w+)","headline"', page) == ["TechArticle"] and "FAQPage" not in page
    for name in ("index.html", "quickstart.html", "reference.html", "guides.html"):
        assert 'href="/guides/apps"' in _read(out, name), name
    assert d.SITE + "/guides/apps" in _read(out, ".well-known/api-catalog") and "https://dealsapi.dev/guides/apps" in _public_readme()


def test_the_google_places_guide_dates_its_prices_and_links_googles_pages():
    out = _build()
    page, limits = _read(out, "guides/google-places.html"), " ".join(_read(out, "limits.md").split())
    text = " ".join(_read(out, "guides/google-places.md").split())
    assert guides.PLACES_READ in text and "We have no connection with Google." in text
    for url in (guides.G_PRICES, guides.G_FIELDS, guides.G_RULES, guides.G_REFERENCE):
        assert f'href="{url}"' in page, url
    for words in ("60 requests in a burst per", "refilled at one per second"):       # the limits page's facts, repeated
        assert words in text and words in limits, words
    assert 'href="/guides/google-places"' in _read(out, "guides/apps.html")


def test_the_app_guides_python_keeps_only_the_restaurants_own_deals():
    """The sample as printed on the page, with a stand-in for the network."""
    import contextlib
    import io
    from unittest import mock
    asked, scope = [], {}

    def answer(body):
        def urlopen(req, timeout):
            asked.append(json.loads(req.data))
            return io.BytesIO(json.dumps(body).encode())
        return mock.patch("urllib.request.urlopen", urlopen)

    with answer(guides.APP_ANSWER), contextlib.redirect_stdout(io.StringIO()) as printed:
        exec(guides.SAMPLES["apps-python"], scope)
        scope["deals_for"]("Taqueria Los Mayas", 37.7829, -122.4628, "tue 6pm")
    assert json.loads(printed.getvalue()) == [guides._app_row(guides.APP_ANSWER)] and asked == [guides.APP_ASK]     # once: cached
    other = {**guides.APP_ANSWER, "also": guides.APP_ANSWER["deals"]}
    for i, body in enumerate(({**other, "match": {"unknown": "X", "deals": 0}}, {k: v for k, v in other.items() if k != "match"},
                              {**other, "match": {"venue": "X", "deals": 0}, "deals": []})):
        with answer(body):
            assert scope["deals_for"]("X", i, 0, "tue 6pm") == []
    with mock.patch("urllib.request.urlopen", side_effect=OSError):
        assert scope["deals_for"]("Y", 0, 0, "tue 6pm") is None


def _public_readme():
    """The public README: its template here, README.md itself in the published copy."""
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    template = os.path.join(root, "ops", "public-export", "templates", "README.md")
    with open(template if os.path.exists(template) else os.path.join(root, "README.md")) as f:
        return f.read()


def test_public_readme_says_what_the_guides_and_the_site_say():
    readme = _public_readme()
    for name in ("claude-code", "cursor", "vscode", "http-curl"):
        assert guides.SAMPLES[name] in readme, f"README differs from guides.SAMPLES[{name!r}]"
    for tag in ("guide-claude", "guide-chatgpt"):
        assert f"`{guides.mcp_url(tag)}`" in readme, tag
    assert not re.search(r"\d[\d,]* restaurants", readme), "a count goes stale: link /coverage, which is rebuilt daily"
    assert guides.ASK_WORDS in readme and guides.CHECKED in readme
    assert d.INVITE.format(email=d.HELLO) in " ".join(readme.split())
    public = {t.name for t in tools.REGISTRY if t.public and not t.switch and t.name not in tools.HIDDEN}
    assert set(re.findall(r"^\| `(\w+)` \|", readme, re.M)) == public


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
    print("ok test_guides")
