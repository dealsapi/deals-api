#!/usr/bin/env python3
"""The website and /app are light unless this device chose dark with the switch under the footer's "Settings" (atlas/static/theme.js).

  .venv/bin/python tests/test_theme.py
"""
import _nomodel  # noqa: F401  first: no test reaches a model
import os
import re

from dealfinder import devsite as D, near
from dealfinder.atlas import webapp

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _read(*parts):
    with open(os.path.join(REPO, *parts), encoding="utf-8") as f:
        return f.read()


SHEETS = {"site/style.css": _read("site", "style.css"), "app.css": _read("dealfinder", "atlas", "static", "app.css")}
THEME = _read("dealfinder", "atlas", "static", "theme.js")


def _palette(css: str, selector: str) -> dict:
    body = re.search(rf"^{re.escape(selector)}\s*\{{(.*?)\}}", css, re.S | re.M)[1]
    return dict(re.findall(r"(--[a-z-]+):\s*(#[0-9a-f]{6})", body))


def _contrast(a: str, b: str) -> float:
    def lum(c):
        v = [int(c[i:i + 2], 16) / 255 for i in (1, 3, 5)]
        r, g, b_ = [x / 12.92 if x <= 0.04045 else ((x + 0.055) / 1.055) ** 2.4 for x in v]
        return 0.2126 * r + 0.7152 * g + 0.0722 * b_
    hi, lo = sorted((lum(a), lum(b)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


def test_the_system_setting_never_picks_the_page_colours():
    for name, text in {**SHEETS, "logo.svg": _read("site", "assets", "logo.svg"), "theme.js": THEME,
                       "map.js": _read("site", "assets", "map.js"), "map.css": _read("site", "assets", "map.css"),
                       "webapp.py": _read("dealfinder", "atlas", "webapp.py")}.items():
        assert "prefers-color-scheme" not in text, name


def test_one_dark_palette_per_sheet_and_both_themes_are_readable():
    for name, css in SHEETS.items():
        assert css.count("color-scheme: dark") + css.count("color-scheme:dark") == 1, name
        dark_sel = ':root[data-theme="dark"]' if name == "app.css" else ":root:is([data-theme=dark],:has(.photo.dark))"
        light, dark = _palette(css, ":root"), _palette(css, dark_sel)
        assert set(light) == set(dark), name
        paper, ink = ("--surface", "--ink") if name == "app.css" else ("--paper", "--fg")
        for p in (light, dark):
            for fg, bg in ((ink, paper), (ink, "--bg"), ("--muted", paper)):        # text: AA 4.5
                assert _contrast(p[fg], p[bg]) >= 4.5, (name, fg, bg, p[fg], p[bg])
            assert _contrast(p["--line"], p[paper]) >= 3, name                       # rules and field borders
            if "--danger" in p:
                assert _contrast(p["--danger"], p[paper]) >= 4.5, name


def test_one_script_stores_only_the_choice_and_every_page_loads_it_before_the_body():
    assert re.findall(r"localStorage\.\w+\(([^)]*)\)", THEME) == ['"theme"', '"theme", dark ? "dark" : "light"']
    for bad in ("fetch(", "cookie", "sendBeacon", "XMLHttpRequest", "http"):
        assert bad not in THEME, bad
    assert 'setAttribute("aria-pressed"' in THEME and "Dark mode" in THEME
    assert "<summary>Settings</summary>" in THEME and 'querySelector("footer")' in THEME and " open" not in THEME.split("innerHTML")[1].split("\n")[0]
    page = D.layout("/x", "t", "d", "<p>b</p>")
    head = page.split("</head>")[0]
    assert head.index('href="/style.css"') < head.index('<script src="/assets/theme.js"></script>')   # not deferred
    assert "Dark mode" not in page                                           # the switch is the script's: no new words
    app = webapp.page_html()
    assert re.search(r'<script src="/app/static/theme\.js\?v=\w+"></script>', app.split("</head>")[0])
    assert app.count('name="theme-color"') == 1 and "theme.js" in webapp.FILES
    assert os.path.exists(os.path.join(os.path.dirname(near.APP_JS), "theme.js"))


def test_app_shows_the_websites_own_logo():
    assert "url(/app/static/logo.svg)" in SHEETS["app.css"] and "logo.svg" in webapp.FILES
    assert webapp.LOGO == webapp.Path(REPO) / "site" / "assets" / "logo.svg" and webapp.LOGO.is_file()


def test_the_worker_lets_pages_run_our_script_and_leaves_the_bot_page_alone():
    js = _read("site", "worker.js")
    assert """const CSP_PAGE = CSP.replace("style-src", "script-src 'self'; style-src");""" in js
    assert "? CSP_BOT :" in js and ": CSP_PAGE);" in js
    assert "script-src" not in js.split("const CSP_BOT =")[1].split(";\n")[0]


if __name__ == "__main__":
    for k, v in list(globals().items()):
        if k.startswith("test_") and callable(v):
            v()
            print("ok", k)
