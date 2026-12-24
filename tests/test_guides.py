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
    for slug, tag, *_ in guides.GUIDES:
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


def test_samples_parse():
    assert guides.ASK_ARGS == d.EXAMPLE_ASK
    for name, s in guides.SAMPLES.items():
        if name in ("cursor", "vscode"):
            assert "deals" in json.loads(s)["mcpServers"]
        elif name not in ("claude-code", "http-curl"):
            compile(s, name, "exec")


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
